"""
ForaGo Backend - FastAPI + PostgreSQL
Main application file with routes and configuration.
"""

import logging
import logging.handlers
import hashlib
import math
import secrets
from contextlib import asynccontextmanager
from typing import Any, Dict, List, Literal, Optional
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import FastAPI, HTTPException, Depends, Query, Response, status, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, field_validator, model_validator

from config import settings
from database import init_db, close_db, run_migrations
from auth import (
    AuthUser,
    get_current_user,
    get_optional_current_user,
    validate_auth_configuration,
)
from r2_storage import (
    MAX_FIND_IMAGE_SIZE_BYTES,
    delete_find_image_objects,
    generate_find_image_upload_plans,
    get_find_image_object_sizes,
    is_r2_configured,
)
from version import __version__
from queries import (
    strip_diacritics,
    query_public_finds,
    query_private_finds,
    query_finds_nearby,
    insert_find,
    insert_find_images,
    get_find_by_id,
    update_find as db_update_find,
    delete_find as db_delete_find,
    ensure_user_profile,
    get_user_profile,
    user_has_role,
    create_moderation_report,
    list_moderation_reports,
    moderate_content,
    resolve_moderation_report,
    list_moderation_audit,
    list_top_categories,
    list_category_items,
    create_category_item,
    resolve_item_context,
    resolve_category_ids,
    update_user_profile,
    insert_find_comment,
    delete_find_comment,
    set_find_like,
    FindGroupError,
    FindImageLimitError,
    MAX_FIND_IMAGES,
    MAX_FIND_GROUP_SIZE,
    get_find_owner,
    get_find_group_members,
    dissolve_find_group,
    soft_delete_find_image,
    create_find_share,
    revoke_find_shares,
    resolve_find_share,
    MessageError,
    MAX_MESSAGE_LENGTH,
    search_message_recipients,
    create_message_conversation,
    send_message,
    list_message_conversations,
    get_message_unread_count,
    list_conversation_messages,
    mark_conversation_read,
    block_message_user,
    unblock_message_user,
    list_blocked_message_users,
)

# ============ LOGGING SETUP ============
logging.basicConfig(
    level=getattr(logging, settings.log_level),
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

# ============ CONFIG ============
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Initialize and cleanup application resources."""
    logger.info("🚀 ForaGo API starting up")
    logger.info("📖 Docs: http://localhost:8000/docs")
    logger.info("🔧 ReDoc: http://localhost:8000/redoc")
    logger.info("🗂️ Data source mode: %s", settings.data_source_mode)

    try:
        settings.validate_startup()
        validate_auth_configuration(is_production=settings.is_production())
    except Exception as e:
        logger.error("Startup validation failed: %s", e, exc_info=True)
        raise

    if settings.data_source_mode == "db":
        try:
            await init_db()
            await run_migrations()
            logger.info("✓ Database initialized and migrations applied")
        except Exception as e:
            logger.error("Database initialization failed: %s", e, exc_info=True)
            raise

    try:
        yield
    finally:
        if settings.data_source_mode == "db":
            try:
                await close_db()
                logger.info("✓ Database pool closed")
            except Exception as e:
                logger.error("Database shutdown error: %s", e, exc_info=True)


app = FastAPI(
    title="ForaGo API",
    version=__version__,
    description="Backend for ForaGo bushcraft app",
    lifespan=lifespan,
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
)

# Middleware: CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.get_parsed_cors_origins(),
    allow_origin_regex=r"^https://([a-zA-Z0-9-]+\.)*forago\.pages\.dev$|^https?://(localhost|127\.0\.0\.1)(:\d+)?$",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Middleware: Compression
app.add_middleware(GZipMiddleware, minimum_size=1000)

# ============ SCHEMAS (Pydantic) ============
class LatLng(BaseModel):
    latitude: float
    longitude: float

class RecordImageRef(BaseModel):
    id: Optional[str] = None
    thumbnailUrl: str
    fullUrl: str
    storageRef: Optional[str] = None

class RecordComment(BaseModel):
    id: str
    userId: str
    displayNickname: Optional[str] = None
    text: str
    createdAt: datetime
    isMisidentificationReport: bool = False


class CreateCommentRequest(BaseModel):
    text: str
    isMisidentificationReport: bool = False

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Comment text must not be empty")
        if len(normalized) > 1000:
            raise ValueError("Comment text must be at most 1000 characters")
        return normalized


class ModerationReasonRequest(BaseModel):
    reason: str

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        value = value.strip()
        if not value or len(value) > 1000:
            raise ValueError("Reason must contain 1 to 1000 characters")
        return value


class CreateModerationReportRequest(ModerationReasonRequest):
    findId: UUID
    commentId: Optional[UUID] = None


class ModerationReportResponse(BaseModel):
    id: str
    reporterId: str
    findId: str
    commentId: Optional[str]
    reason: str
    status: Literal["open", "resolved"]
    createdAt: datetime
    title: Optional[str]
    description: Optional[str]
    findAuthor: str
    latitude: float
    longitude: float
    commentText: Optional[str]
    commentAuthor: Optional[str]
    hidden: bool
    images: List[RecordImageRef] = Field(default_factory=list)


class ModerationAuditResponse(BaseModel):
    id: str
    adminId: str
    action: Literal["hide", "restore", "resolve_report"]
    findId: Optional[str]
    commentId: Optional[str]
    reportId: Optional[str]
    reason: str
    createdAt: datetime


class MessageStartRequest(BaseModel):
    recipientUserId: UUID
    text: str

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Message text must not be empty")
        if len(normalized) > MAX_MESSAGE_LENGTH:
            raise ValueError(
                f"Message text must be at most {MAX_MESSAGE_LENGTH} characters"
            )
        return normalized


class MessageSendRequest(BaseModel):
    text: str

    @field_validator("text")
    @classmethod
    def validate_text(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("Message text must not be empty")
        if len(normalized) > MAX_MESSAGE_LENGTH:
            raise ValueError(
                f"Message text must be at most {MAX_MESSAGE_LENGTH} characters"
            )
        return normalized


class MessageConversationResponse(BaseModel):
    conversationId: str
    conversationType: Literal["direct", "admin"]
    peerUserId: str
    peerNickname: str
    lastMessage: Optional[str] = None
    lastMessageAt: Optional[datetime] = None
    unreadCount: int
    blockedByMe: bool
    blockedByPeer: bool
    canSend: bool


class MessageResponse(BaseModel):
    id: str
    senderUserId: str
    senderRole: Literal["user", "admin"]
    senderNickname: Optional[str] = None
    text: str
    createdAt: datetime


class MessageStartedResponse(BaseModel):
    conversationId: str


class MessageRecipientResponse(BaseModel):
    userId: str
    displayNickname: str


class MessageUnreadCountResponse(BaseModel):
    unreadCount: int


class BlockedMessageUserResponse(BaseModel):
    userId: str
    displayNickname: Optional[str] = None


class PublicFindRecord(BaseModel):
    id: str
    userId: str
    displayNickname: Optional[str] = None
    date: datetime
    categoryPaths: List[List[str]]
    title: Optional[str] = None
    description: str
    clusterHash: str
    period: Optional[str] = None
    topCategorySlug: Optional[str] = None
    itemId: Optional[str] = None
    tagItemIds: List[str] = Field(default_factory=list)
    itemLabel: Optional[str] = None
    itemLabels: List[str] = Field(default_factory=list)
    images: List[RecordImageRef] = Field(default_factory=list)
    comments: List[RecordComment] = Field(default_factory=list)
    likeCount: int = 0
    likedByMe: bool = False
    misidentificationCount: int = 0
    identificationHelpRequested: bool = False
    groupHasIdentificationHelpRequested: bool = False
    groupId: Optional[str] = None
    groupSeq: Optional[int] = None
    groupCount: int = 1


class LikeState(BaseModel):
    likeCount: int
    likedByMe: bool

class PrivateFindRecord(PublicFindRecord):
    location: LatLng
    capturedAt: Optional[datetime] = None


class GroupMemberRecord(PublicFindRecord):
    """Find inside a group; location and capturedAt are set only for the owner."""
    location: Optional[LatLng] = None
    capturedAt: Optional[datetime] = None


class CreateFindShareRequest(BaseModel):
    scope: Literal["find", "group"]


class ResolveFindShareRequest(BaseModel):
    token: str


class FindShareResponse(BaseModel):
    token: str


class AuthMeResponse(BaseModel):
    userId: str
    issuer: Optional[str] = None
    audience: Optional[str] = None


class UserProfileResponse(BaseModel):
    userId: str
    accountTier: str
    badge: Optional[str] = None
    lastActionAt: Optional[datetime] = None
    languageCode: str
    mapCenterLat: float
    mapCenterLng: float
    mapZoom: float
    defaultCategory: str
    displayNickname: str
    displayName: Optional[str] = None
    avatarUrl: Optional[str] = None
    createdAt: datetime
    updatedAt: datetime
    badges: List[str] = Field(default_factory=list)
    isAdmin: bool = False


class UpdateUserProfileRequest(BaseModel):
    displayNickname: Optional[str] = None
    displayName: Optional[str] = None
    avatarUrl: Optional[str] = None
    languageCode: Optional[str] = None
    mapCenterLat: Optional[float] = None
    mapCenterLng: Optional[float] = None
    mapZoom: Optional[float] = None
    defaultCategory: Optional[str] = None

    @field_validator("displayNickname")
    @classmethod
    def validate_display_nickname(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        value = v.strip()
        if len(value) < 3:
            raise ValueError("displayNickname must be at least 3 characters")
        if len(value) > 40:
            raise ValueError("displayNickname must be at most 40 characters")
        return value

    @field_validator("languageCode")
    @classmethod
    def validate_language_code(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        value = v.strip().lower()
        allowed = {"sk", "cs", "en", "de", "pl", "hu"}
        if value not in allowed:
            raise ValueError(f"languageCode must be one of {sorted(allowed)}")
        return value

    @field_validator("mapZoom")
    @classmethod
    def validate_map_zoom(cls, v: Optional[float]) -> Optional[float]:
        if v is None:
            return v
        if v < 1 or v > 22:
            raise ValueError("mapZoom must be between 1 and 22")
        return v


class TopCategoryResponse(BaseModel):
    id: str
    slug: str
    iconKey: Optional[str] = None
    label: str
    sortOrder: int


class CategoryItemResponse(BaseModel):
    id: str
    categoryId: str
    categorySlug: str
    topCategorySlug: str
    topCategoryLabel: str
    canonicalKey: Optional[str] = None
    title: str
    descriptionText: Optional[str] = None
    imageUrl: Optional[str] = None
    ownerType: str
    approvalState: str
    promotedToAdmin: bool
    createdByUserId: str


class CreateCategoryItemRequest(BaseModel):
    topCategorySlug: str
    categorySlug: Optional[str] = None
    title: str
    descriptionText: Optional[str] = None

    @field_validator("topCategorySlug")
    @classmethod
    def validate_top_category_slug(cls, v: str) -> str:
        value = v.strip().lower()
        if len(value) < 2:
            raise ValueError("topCategorySlug must be at least 2 characters")
        return value

    @field_validator("categorySlug")
    @classmethod
    def validate_category_slug(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        value = v.strip().lower()
        return value or None

    @field_validator("title")
    @classmethod
    def validate_title(cls, v: str) -> str:
        value = v.strip()
        if len(value) < 2:
            raise ValueError("title must be at least 2 characters")
        if len(value) > 80:
            raise ValueError("title must be at most 80 characters")
        return value

    @field_validator("descriptionText")
    @classmethod
    def validate_description_text(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        value = v.strip()
        return value or None

VALID_PERIODS = {
    "JAN_1", "JAN_2", "FEB_1", "FEB_2", "MAR_1", "MAR_2",
    "APR_1", "APR_2", "MAY_1", "MAY_2", "JUN_1", "JUN_2",
    "JUL_1", "JUL_2", "AUG_1", "AUG_2", "SEP_1", "SEP_2",
    "OCT_1", "OCT_2", "NOV_1", "NOV_2", "DEC_1", "DEC_2",
}


class CreateFindRequest(BaseModel):
    # id/groupId are generated by the client so retries (offline queue) are idempotent.
    id: Optional[str] = None
    groupId: Optional[str] = None
    groupAnchorId: Optional[str] = None
    startGroup: bool = False
    groupSeq: Optional[int] = Field(default=None, ge=1)
    capturedAt: Optional[datetime] = None
    date: datetime
    categoryPaths: Optional[List[List[str]]] = None
    title: Optional[str] = None
    description: str
    location: LatLng
    clusterHash: str
    itemId: Optional[str] = None
    tagItemIds: Optional[List[str]] = None
    period: Optional[str] = None
    identificationHelpRequested: bool = False

    @field_validator('id', 'groupId', 'groupAnchorId')
    @classmethod
    def validate_uuid(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return v
        try:
            return str(UUID(v))
        except ValueError:
            raise ValueError('Expected a UUID')

    @model_validator(mode='after')
    def validate_group_fields(self) -> 'CreateFindRequest':
        if self.groupAnchorId is not None and (
            self.groupId is not None or self.startGroup or self.groupSeq is not None
        ):
            raise ValueError('groupAnchorId cannot be combined with groupId, startGroup or groupSeq')
        if self.groupSeq is not None and self.groupId is None and not self.startGroup:
            raise ValueError('groupSeq requires groupId or startGroup')
        return self

    @field_validator('period')
    @classmethod
    def validate_period(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in VALID_PERIODS:
            raise ValueError(f'Invalid period "{v}". Valid values: {sorted(VALID_PERIODS)}')
        return v


class UpdateFindRequest(BaseModel):
    date: Optional[datetime] = None
    categoryPaths: Optional[List[List[str]]] = None
    title: Optional[str] = None
    description: Optional[str] = None
    location: Optional[LatLng] = None
    itemId: Optional[str] = None
    tagItemIds: Optional[List[str]] = None
    period: Optional[str] = None
    identificationHelpRequested: Optional[bool] = None

    @field_validator('period')
    @classmethod
    def validate_period(cls, v: Optional[str]) -> Optional[str]:
        if v is not None and v not in VALID_PERIODS:
            raise ValueError(f'Invalid period "{v}". Valid values: {sorted(VALID_PERIODS)}')
        return v


class PresignFindImagesRequest(BaseModel):
    imageIds: List[str]


class PresignedFindImageUpload(BaseModel):
    imageId: str
    storageRef: str
    thumbnailUploadUrl: str
    fullUploadUrl: str
    thumbnailUrl: str
    fullUrl: str


class PresignFindImagesResponse(BaseModel):
    uploads: List[PresignedFindImageUpload]


class AttachFindImagesRequest(BaseModel):
    images: List[RecordImageRef]


def _normalize_tag_item_ids(tag_item_ids: Optional[List[str]], item_id: Optional[str]) -> List[str]:
    """Merge legacy primary item and new tag items into a deduplicated list."""
    normalized: List[str] = []
    seen = set()

    for candidate in ([item_id] if item_id is not None else []) + list(tag_item_ids or []):
        value = candidate.strip() if isinstance(candidate, str) else ""
        if not value or value in seen:
            continue
        seen.add(value)
        normalized.append(value)

    return normalized


def _validate_category_item_ids(item_id: Optional[str], tag_item_ids: Optional[List[str]]) -> None:
    """Reject synthetic or malformed item keys before PostgreSQL UUID casts."""
    candidates = ([item_id] if item_id is not None else []) + (tag_item_ids or [])
    for candidate in candidates:
        try:
            UUID(candidate)
        except (AttributeError, TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail="Invalid category item ID; expected a UUID.",
            )


async def _resolve_tag_item_contexts(
    *,
    user_id: str,
    language_code: str,
    tag_item_ids: List[str],
) -> List[Dict[str, Any]]:
    """Resolve all requested tag items and return their category contexts."""
    contexts: List[Dict[str, Any]] = []

    for tag_item_id in tag_item_ids:
        item_context = await resolve_item_context(
            user_id=user_id,
            item_id=tag_item_id,
            language_code=language_code,
        )
        if item_context is None:
            raise HTTPException(status_code=400, detail="Invalid or inaccessible itemId")
        contexts.append(item_context)

    return contexts


def _category_slugs_from_paths(category_paths: Optional[List[List[str]]]) -> List[str]:
    """Extract unique top-level slugs from client-provided category paths."""
    slugs: List[str] = []
    for path in category_paths or []:
        if not path or not isinstance(path[0], str):
            continue
        slug = path[0].strip().lower()
        if slug and slug not in slugs:
            slugs.append(slug)
    return slugs

# ============ MOCK DATA (temporary) ============
MOCK_FINDS = {
    "rec_001": PrivateFindRecord(
        id="rec_001",
        userId="user_jan",
        date=datetime.now(),
        categoryPaths=[["nature", "forest", "tree"]],
        description="Tall oak tree near village",
        clusterHash="48.71_19.15",
        location=LatLng(latitude=48.7145, longitude=19.1523),
    ),
    "rec_002": PublicFindRecord(
        id="rec_002",
        userId="user_maria",
        date=datetime.now(),
        categoryPaths=[["edible", "mushroom", "porcini"]],
        description="Porcini mushrooms found",
        clusterHash="48.71_19.15",
    ),
}

MOCK_PROFILES = {
    "user_jan": {
        "userId": "user_jan",
        "accountTier": "free",
        "badge": None,
        "lastActionAt": datetime.now(),
        "languageCode": "sk",
        "mapCenterLat": 48.1486,
        "mapCenterLng": 17.1077,
        "mapZoom": 11.0,
        "defaultCategory": "nature/forest",
        "displayNickname": "jan",
        "displayName": "Jan",
        "avatarUrl": None,
        "createdAt": datetime.now(),
        "updatedAt": datetime.now(),
        "badges": [],
    }
}


def _derive_fallback_nickname(user_id: str, email: Optional[str]) -> str:
    """Derive a fallback display nickname from user_id or email."""
    if email:
        candidate = email.split("@", 1)[0].strip().lower()
        candidate = "".join(ch for ch in candidate if ch.isalnum() or ch in {"_", "-"})
        if len(candidate) >= 3:
            return candidate[:40]
    return f"user_{user_id.replace('-', '')[:8]}"


def _derive_fallback_display_name(email: Optional[str], nickname: str) -> str:
    """Derive a fallback display name from email or nickname."""
    if email:
        local = email.split("@", 1)[0].strip()
        if local:
            return local[:80]
    return nickname


def _public_records_from_mock() -> List["PublicFindRecord"]:
    """Get all public finds from mock data."""
    return [
        find
        for find in MOCK_FINDS.values()
        if isinstance(find, PublicFindRecord)
        and not isinstance(find, PrivateFindRecord)
    ]


def _private_records_from_mock() -> List["PrivateFindRecord"]:
    """Get all private finds from mock data for current user."""
    return [
        find for find in MOCK_FINDS.values() if isinstance(find, PrivateFindRecord)
    ]


def _matches_category_filter(record: PublicFindRecord, category: Optional[str]) -> bool:
    if not category:
        return True

    segments = [segment for segment in category.split("/") if segment]
    if not segments:
        return True

    for path in record.categoryPaths:
        if len(path) < len(segments):
            continue
        if path[: len(segments)] == segments:
            return True
    return False


def _matches_date_filter(
    record: PublicFindRecord,
    from_date: Optional[datetime],
    to_date: Optional[datetime],
) -> bool:
    if from_date and record.date < from_date:
        return False
    if to_date and record.date > to_date:
        return False
    return True


def _matches_period_filter(
    record: PublicFindRecord,
    period: Optional[str],
    periods: Optional[List[str]] = None,
) -> bool:
    effective_periods = set(([period] if period else []) + list(periods or []))
    if not effective_periods:
        return True
    return record.period in effective_periods


def _validate_filter_periods(period: Optional[str], periods: Optional[List[str]]) -> None:
    invalid_periods = {
        value for value in ([period] if period else []) + list(periods or [])
        if value not in VALID_PERIODS
    }
    if invalid_periods:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid period filter: {sorted(invalid_periods)}",
        )


def _normalize_search_query(value: Optional[str]) -> Optional[str]:
    """Trim and bound user-entered full-text queries."""
    if value is None:
        return None
    normalized = " ".join(value.split())
    if not normalized:
        return None
    if len(normalized) > 120:
        raise HTTPException(status_code=400, detail="Search query must be at most 120 characters")
    return normalized


# ============ ROUTES ============

async def _require_moderation_admin(
    current_user: AuthUser = Depends(get_current_user),
) -> AuthUser:
    if settings.data_source_mode != "db":
        raise HTTPException(status_code=501, detail="Moderation requires db mode")
    if not await user_has_role(current_user.user_id, "admin"):
        raise HTTPException(status_code=403, detail="admin_required")
    return current_user


@app.post("/api/reports", status_code=status.HTTP_201_CREATED)
async def report_content(
    request: CreateModerationReportRequest,
    current_user: AuthUser = Depends(get_current_user),
):
    if settings.data_source_mode != "db":
        raise HTTPException(status_code=501, detail="Reports require db mode")
    try:
        created = await create_moderation_report(
            current_user.user_id, str(request.findId),
            str(request.commentId) if request.commentId else None,
            request.reason,
        )
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "23505":
            raise HTTPException(status_code=409, detail="report_already_open") from exc
        raise
    if not created:
        raise HTTPException(status_code=404, detail="Content not found")
    return {"created": True}


@app.get("/api/admin/reports", response_model=List[ModerationReportResponse])
async def get_moderation_reports(
    status_filter: Literal["open", "resolved"] = Query("open", alias="status"),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: AuthUser = Depends(_require_moderation_admin),
):
    return await list_moderation_reports(status_filter, limit, offset)


@app.post("/api/admin/content/{kind}/{content_id}/{action}", status_code=204)
async def moderate_find_or_comment(
    kind: Literal["find", "comment"],
    content_id: UUID,
    action: Literal["hide", "restore"],
    request: ModerationReasonRequest,
    current_user: AuthUser = Depends(_require_moderation_admin),
):
    try:
        changed = await moderate_content(
            current_user.user_id, kind, str(content_id), action, request.reason,
        )
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "23505":
            raise HTTPException(status_code=409, detail="moderation_conflict") from exc
        raise
    if not changed:
        raise HTTPException(status_code=404, detail="Content not found or action unavailable")
    return Response(status_code=204)


@app.post("/api/admin/reports/{report_id}/resolve", status_code=204)
async def resolve_report(
    report_id: UUID,
    request: ModerationReasonRequest,
    current_user: AuthUser = Depends(_require_moderation_admin),
):
    if not await resolve_moderation_report(
        current_user.user_id, str(report_id), request.reason,
    ):
        raise HTTPException(status_code=404, detail="Open report not found")
    return Response(status_code=204)


@app.get("/api/admin/audit", response_model=List[ModerationAuditResponse])
async def get_moderation_audit(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: AuthUser = Depends(_require_moderation_admin),
):
    return await list_moderation_audit(limit, offset)


@app.get("/api/auth/me", response_model=AuthMeResponse)
async def auth_me(current_user: AuthUser = Depends(get_current_user)):
    """Return identity resolved from Bearer token."""
    claims = current_user.claims
    audience = claims.get("aud")
    if isinstance(audience, list):
        audience = ",".join(audience)
    if audience is not None and not isinstance(audience, str):
        audience = str(audience)

    issuer = claims.get("iss")
    if issuer is not None and not isinstance(issuer, str):
        issuer = str(issuer)

    return AuthMeResponse(
        userId=current_user.user_id,
        issuer=issuer,
        audience=audience,
    )


async def _user_profile_response(profile: dict, user_id: str) -> UserProfileResponse:
    return UserProfileResponse(
        **{
            **profile,
            "isAdmin": await user_has_role(user_id, "admin"),
        }
    )


@app.get("/api/profile", response_model=UserProfileResponse)
async def get_profile(current_user: AuthUser = Depends(get_current_user)):
    """Return authenticated user's editable profile and preferences."""
    try:
        if settings.data_source_mode == "db":
            claims = current_user.claims
            email_claim = claims.get("email")
            email = email_claim if isinstance(email_claim, str) else None

            nickname = _derive_fallback_nickname(current_user.user_id, email)
            display_name = _derive_fallback_display_name(email, nickname)

            profile = await get_user_profile(current_user.user_id)
            if profile is None:
                profile = await ensure_user_profile(
                    user_id=current_user.user_id,
                    fallback_nickname=nickname,
                    fallback_display_name=display_name,
                )
            return await _user_profile_response(profile, current_user.user_id)

        if current_user.user_id not in MOCK_PROFILES:
            claims = current_user.claims
            email_claim = claims.get("email")
            email = email_claim if isinstance(email_claim, str) else None
            nickname = _derive_fallback_nickname(current_user.user_id, email)
            MOCK_PROFILES[current_user.user_id] = {
                "userId": current_user.user_id,
                "accountTier": "free",
                "badge": None,
                "lastActionAt": datetime.now(),
                "languageCode": "sk",
                "mapCenterLat": 48.1486,
                "mapCenterLng": 17.1077,
                "mapZoom": 11.0,
                "defaultCategory": "nature/forest",
                "displayNickname": nickname,
                "displayName": _derive_fallback_display_name(email, nickname),
                "avatarUrl": None,
                "createdAt": datetime.now(),
                "updatedAt": datetime.now(),
                "badges": [],
            }
        return UserProfileResponse(**MOCK_PROFILES[current_user.user_id])
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load profile: {str(e)}")


@app.patch("/api/profile", response_model=UserProfileResponse)
async def patch_profile(
    request: UpdateUserProfileRequest,
    current_user: AuthUser = Depends(get_current_user),
):
    """Update authenticated user's profile preferences."""
    try:
        if settings.data_source_mode == "db":
            updated = await update_user_profile(
                user_id=current_user.user_id,
                display_nickname=request.displayNickname,
                display_name=request.displayName,
                avatar_url=request.avatarUrl,
                language_code=request.languageCode,
                map_center_lat=request.mapCenterLat,
                map_center_lng=request.mapCenterLng,
                map_zoom=request.mapZoom,
                default_category=request.defaultCategory,
            )
            if updated is None:
                raise HTTPException(status_code=404, detail="Profile not found")
            return await _user_profile_response(updated, current_user.user_id)

        if current_user.user_id not in MOCK_PROFILES:
            _ = await get_profile(current_user)

        profile = MOCK_PROFILES[current_user.user_id]
        updates = {
            "displayNickname": request.displayNickname,
            "displayName": request.displayName,
            "avatarUrl": request.avatarUrl,
            "languageCode": request.languageCode,
            "mapCenterLat": request.mapCenterLat,
            "mapCenterLng": request.mapCenterLng,
            "mapZoom": request.mapZoom,
            "defaultCategory": request.defaultCategory,
        }
        for key, value in updates.items():
            if value is not None:
                profile[key] = value
        profile["updatedAt"] = datetime.now()
        return UserProfileResponse(**profile)
    except HTTPException:
        raise
    except Exception as e:
        detail = str(e)
        if "ux_profiles_display_nickname_lower" in detail or "duplicate key" in detail.lower():
            raise HTTPException(status_code=409, detail="Display nickname is already in use")
        raise HTTPException(status_code=500, detail=f"Failed to update profile: {detail}")


def _raise_message_error(error: MessageError) -> None:
    status_by_code = {
        "message_self": 400,
        "message_recipient_unavailable": 404,
        "message_conversation_unavailable": 409,
        "message_conversation_not_found": 404,
        "message_forbidden": 404,
        "message_blocked": 403,
        "message_admin_required": 403,
        "message_rate_limited": 429,
    }
    raise HTTPException(
        status_code=status_by_code.get(error.code, 400),
        detail=error.code,
    ) from error


def _require_message_database() -> None:
    if settings.data_source_mode != "db":
        raise HTTPException(status_code=503, detail="Messaging requires database mode")


@app.get(
    "/api/messages/conversations",
    response_model=List[MessageConversationResponse],
)
async def get_message_conversations(
    current_user: AuthUser = Depends(get_current_user),
):
    _require_message_database()
    return await list_message_conversations(
        user_id=current_user.user_id,
    )


@app.get(
    "/api/messages/unread-count",
    response_model=MessageUnreadCountResponse,
)
async def get_message_unread_count_route(
    current_user: AuthUser = Depends(get_current_user),
):
    _require_message_database()
    count = await get_message_unread_count(
        user_id=current_user.user_id,
    )
    return MessageUnreadCountResponse(unreadCount=count)


@app.get(
    "/api/messages/recipients",
    response_model=List[MessageRecipientResponse],
)
async def get_message_recipients(
    q: str = Query(min_length=2, max_length=40),
    current_user: AuthUser = Depends(get_current_user),
):
    _require_message_database()
    recipients = await search_message_recipients(
        user_id=current_user.user_id,
        search_query=q,
    )
    return [MessageRecipientResponse(**recipient) for recipient in recipients]


@app.get(
    "/api/messages/admin/recipients",
    response_model=List[MessageRecipientResponse],
)
async def get_admin_message_recipients(
    q: str = Query(min_length=2, max_length=40),
    current_user: AuthUser = Depends(get_current_user),
):
    _require_message_database()
    if not await user_has_role(current_user.user_id, "admin"):
        raise HTTPException(status_code=403, detail="message_admin_required")
    recipients = await search_message_recipients(
        user_id=current_user.user_id,
        search_query=q,
        admin_search=True,
    )
    return [MessageRecipientResponse(**recipient) for recipient in recipients]


@app.post(
    "/api/messages/conversations",
    response_model=MessageStartedResponse,
    status_code=status.HTTP_201_CREATED,
)
async def start_message_conversation(
    request: MessageStartRequest,
    current_user: AuthUser = Depends(get_current_user),
):
    _require_message_database()
    try:
        conversation_id = await create_message_conversation(
            user_id=current_user.user_id,
            recipient_user_id=str(request.recipientUserId),
            text=request.text,
            conversation_type="direct",
        )
        return MessageStartedResponse(conversationId=conversation_id)
    except MessageError as error:
        _raise_message_error(error)


@app.post(
    "/api/messages/admin/conversations",
    response_model=MessageStartedResponse,
    status_code=status.HTTP_201_CREATED,
)
async def start_admin_message_conversation(
    request: MessageStartRequest,
    current_user: AuthUser = Depends(get_current_user),
):
    _require_message_database()
    if not await user_has_role(current_user.user_id, "admin"):
        raise HTTPException(status_code=403, detail="message_admin_required")
    try:
        conversation_id = await create_message_conversation(
            user_id=current_user.user_id,
            recipient_user_id=str(request.recipientUserId),
            text=request.text,
            conversation_type="admin",
        )
        return MessageStartedResponse(conversationId=conversation_id)
    except MessageError as error:
        _raise_message_error(error)


@app.get(
    "/api/messages/conversations/{conversation_id}/messages",
    response_model=List[MessageResponse],
)
async def get_conversation_messages_route(
    conversation_id: str,
    limit: int = Query(default=50, ge=1, le=100),
    current_user: AuthUser = Depends(get_current_user),
):
    _validate_uuid_path(conversation_id)
    _require_message_database()
    try:
        messages = await list_conversation_messages(
            conversation_id=conversation_id,
            user_id=current_user.user_id,
            limit=limit,
        )
        if not await mark_conversation_read(
            conversation_id=conversation_id,
            user_id=current_user.user_id,
        ):
            raise HTTPException(status_code=404, detail="Message conversation not found")
        return [MessageResponse(**message) for message in messages]
    except MessageError as error:
        _raise_message_error(error)


@app.post(
    "/api/messages/conversations/{conversation_id}/messages",
    response_model=MessageResponse,
    status_code=status.HTTP_201_CREATED,
)
async def post_conversation_message(
    conversation_id: str,
    request: MessageSendRequest,
    current_user: AuthUser = Depends(get_current_user),
):
    _validate_uuid_path(conversation_id)
    _require_message_database()
    try:
        message = await send_message(
            conversation_id=conversation_id,
            user_id=current_user.user_id,
            text=request.text,
        )
        return MessageResponse(**message)
    except MessageError as error:
        _raise_message_error(error)


@app.get(
    "/api/messages/blocks",
    response_model=List[BlockedMessageUserResponse],
)
async def get_blocked_message_users(
    current_user: AuthUser = Depends(get_current_user),
):
    _require_message_database()
    users = await list_blocked_message_users(
        blocker_user_id=current_user.user_id,
    )
    return [BlockedMessageUserResponse(**user) for user in users]


@app.put("/api/messages/blocks/{blocked_user_id}", status_code=204)
async def put_message_block(
    blocked_user_id: str,
    current_user: AuthUser = Depends(get_current_user),
):
    _validate_uuid_path(blocked_user_id)
    _require_message_database()
    try:
        await block_message_user(
            blocker_user_id=current_user.user_id,
            blocked_user_id=blocked_user_id,
        )
        return Response(status_code=204)
    except MessageError as error:
        _raise_message_error(error)


@app.delete("/api/messages/blocks/{blocked_user_id}", status_code=204)
async def delete_message_block(
    blocked_user_id: str,
    current_user: AuthUser = Depends(get_current_user),
):
    _validate_uuid_path(blocked_user_id)
    _require_message_database()
    await unblock_message_user(
        blocker_user_id=current_user.user_id,
        blocked_user_id=blocked_user_id,
    )
    return Response(status_code=204)


@app.get("/api/health")
async def health_check():
    """Health check - used by monitoring"""
    return {
        "status": "ok",
        "timestamp": datetime.utcnow(),
        "version": __version__,
        "dataSourceMode": settings.data_source_mode,
    }


@app.get("/api/version")
async def version_info():
    """Return backend version for debugging/monitoring"""
    return {
        "backend": __version__,
        "environment": settings.environment,
        "dataSourceMode": settings.data_source_mode,
    }


@app.get("/api/categories/top", response_model=List[TopCategoryResponse])
async def get_top_categories(current_user: AuthUser = Depends(get_current_user)):
    """Return localized top-level categories."""
    try:
        if settings.data_source_mode != "db":
            return [
                TopCategoryResponse(id="mock-mushrooms", slug="mushrooms", iconKey="mushroom", label="Huby", sortOrder=10),
                TopCategoryResponse(id="mock-herbs", slug="herbs", iconKey="leaf", label="Bylinky", sortOrder=20),
                TopCategoryResponse(id="mock-birds", slug="birds", iconKey="bird", label="Vtaky", sortOrder=30),
                TopCategoryResponse(id="mock-fish", slug="fish", iconKey="fish", label="Ryby", sortOrder=40),
                TopCategoryResponse(id="mock-wildlife", slug="wildlife", iconKey="wildlife", label="Zver", sortOrder=50),
                TopCategoryResponse(id="mock-insects", slug="insects", iconKey="insect", label="Hmyz", sortOrder=60),
            ]

        profile = await get_user_profile(current_user.user_id)
        language_code = (profile or {}).get("languageCode") or "sk"
        rows = await list_top_categories(language_code)
        return [TopCategoryResponse(**row) for row in rows]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load categories: {str(e)}")


@app.get("/api/category-items", response_model=List[CategoryItemResponse])
async def get_category_items(
    topCategorySlug: Optional[str] = None,
    q: Optional[str] = None,
    limit: int = 200,
    offset: int = 0,
    current_user: AuthUser = Depends(get_current_user),
):
    """Single feed of category items: admin + approved + own (visible)."""
    try:
        if limit < 1 or limit > 500:
            raise HTTPException(status_code=400, detail="limit must be between 1 and 500")
        if offset < 0:
            raise HTTPException(status_code=400, detail="offset must be >= 0")

        if settings.data_source_mode != "db":
            return []

        profile = await get_user_profile(current_user.user_id)
        language_code = (profile or {}).get("languageCode") or "sk"

        rows = await list_category_items(
            user_id=current_user.user_id,
            language_code=language_code,
            top_category_slug=topCategorySlug,
            q=q,
            limit=limit,
            offset=offset,
        )
        return [CategoryItemResponse(**row) for row in rows]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load category items: {str(e)}")


@app.post("/api/category-items", response_model=CategoryItemResponse, status_code=status.HTTP_201_CREATED)
async def post_category_item(
    request: CreateCategoryItemRequest,
    current_user: AuthUser = Depends(get_current_user),
):
    """Create a user-owned category item and return its localized payload."""
    try:
        if settings.data_source_mode != "db":
            raise HTTPException(status_code=501, detail="category_item_error_create_unavailable_mock")

        profile = await get_user_profile(current_user.user_id)
        language_code = (profile or {}).get("languageCode") or "sk"
        category_slug = request.categorySlug or request.topCategorySlug

        row = await create_category_item(
            user_id=current_user.user_id,
            language_code=language_code,
            top_category_slug=request.topCategorySlug,
            category_slug=category_slug,
            title=request.title,
            description_text=request.descriptionText,
        )
        return CategoryItemResponse(**row)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create category item: {str(e)}")

# ---------- FINDS ENDPOINTS ----------

@app.post("/api/shares/resolve", response_model=List[PrivateFindRecord])
async def resolve_shared_finds(
    request: ResolveFindShareRequest,
    response: Response,
    current_user: AuthUser = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    if settings.data_source_mode != "db":
        raise HTTPException(status_code=503, detail="Sharing requires database mode")
    if not request.token or len(request.token) > 256:
        raise HTTPException(status_code=404, detail="Share not found")
    token_hash = hashlib.sha256(request.token.encode("utf-8")).hexdigest()
    records = await resolve_find_share(token_hash, current_user.user_id)
    if records is None:
        raise HTTPException(status_code=404, detail="Share not found")
    return records


def _public_share_cluster_hash(value: str) -> str:
    """Keep only the storage grid cell, including for legacy coordinate hashes."""
    parts = value.split("#", 1)[0].split("_")
    if len(parts) != 2:
        raise ValueError("Invalid public find cluster")
    try:
        lat_index, lng_index = (int(part) for part in parts)
    except ValueError:
        lat, lng = (float(part) for part in parts)
        if not math.isfinite(lat) or not math.isfinite(lng) or not (-90 <= lat <= 90 and -180 <= lng <= 180):
            raise ValueError("Invalid public find cluster")
        # Must match ClusteringService.clusterSizeDegrees in the Flutter app.
        lat_index, lng_index = math.floor(lat / 0.27), math.floor(lng / 0.27)
    if not (-334 <= lat_index <= 333 and -667 <= lng_index <= 666):
        raise ValueError("Invalid public find cluster")
    return f"{lat_index}_{lng_index}"


@app.get("/api/finds/public/{find_id}", response_model=PublicFindRecord)
async def get_public_find(
    find_id: str,
    response: Response,
    current_user: AuthUser = Depends(get_current_user),
):
    """Fetch one public find without exposing its exact coordinates."""
    response.headers["Cache-Control"] = "no-store"
    _validate_uuid_path(find_id)
    if settings.data_source_mode == "db":
        records = await query_public_finds(
            find_id=find_id, current_user_id=current_user.user_id
        )
        record = PublicFindRecord(**records[0]) if records else None
    else:
        record = next((r for r in _public_records_from_mock() if r.id == find_id), None)
    if record is None:
        raise HTTPException(status_code=404, detail="Find not found")
    try:
        cluster_hash = _public_share_cluster_hash(record.clusterHash)
    except ValueError as exc:
        logger.error("Invalid public cluster for find %s", find_id)
        raise HTTPException(status_code=500, detail="Invalid public find area") from exc
    return record.model_copy(update={"clusterHash": cluster_hash})


@app.post("/api/finds/{find_id}/shares", response_model=FindShareResponse, status_code=201)
async def create_shared_find(
    find_id: str,
    request: CreateFindShareRequest,
    response: Response,
    current_user: AuthUser = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    _validate_uuid_path(find_id)
    if settings.data_source_mode != "db":
        raise HTTPException(status_code=503, detail="Sharing requires database mode")
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    if not await create_find_share(find_id, current_user.user_id, request.scope, token_hash):
        raise HTTPException(status_code=404, detail="Find or group not found")
    return FindShareResponse(token=token)


@app.delete("/api/finds/{find_id}/shares", status_code=204)
async def revoke_shared_finds(
    find_id: str,
    scope: Literal["find", "group"],
    current_user: AuthUser = Depends(get_current_user),
):
    _validate_uuid_path(find_id)
    if settings.data_source_mode != "db":
        raise HTTPException(status_code=503, detail="Sharing requires database mode")
    if not await revoke_find_shares(find_id, current_user.user_id, scope):
        raise HTTPException(status_code=404, detail="Find or group not found")
    return Response(status_code=204)


@app.get("/api/finds/public", response_model=List[PublicFindRecord])
async def get_public_finds(
    cluster: Optional[str] = None,
    category: Optional[str] = None,
    topCategorySlug: Optional[str] = None,
    itemId: Optional[str] = None,
    tagItemIds: Optional[List[str]] = Query(default=None),
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    period: Optional[str] = None,
    periods: Optional[List[str]] = Query(default=None),
    q: Optional[str] = None,
    identificationHelpRequested: bool = False,
    current_user: Optional[AuthUser] = Depends(get_optional_current_user),
):
    """
    Get all public finds (visible to all users)
    Filter by cluster, category, date range, period
    """
    try:
        _validate_filter_periods(period, periods)
        search_query = _normalize_search_query(q)
        if settings.data_source_mode == "db":
            _validate_category_item_ids(itemId, tagItemIds)
            results_data = await query_public_finds(
                cluster=cluster,
                category=category,
                top_category_slug=topCategorySlug,
                item_id=itemId,
                tag_item_ids=tagItemIds,
                from_date=from_date,
                to_date=to_date,
                period=period,
                periods=periods,
                search_query=search_query,
                current_user_id=current_user.user_id if current_user else None,
                identification_help_requested=identificationHelpRequested,
            )
            return [PublicFindRecord(**r) for r in results_data]
        else:
            # Mock mode
            results = _public_records_from_mock()

            if cluster:
                results = [f for f in results if f.clusterHash == cluster]

            if category:
                results = [f for f in results if _matches_category_filter(f, category)]

            if from_date or to_date:
                results = [f for f in results if _matches_date_filter(f, from_date, to_date)]

            if period or periods:
                results = [f for f in results if _matches_period_filter(f, period, periods)]

            if identificationHelpRequested:
                results = [f for f in results if f.identificationHelpRequested]

            if search_query:
                needle = strip_diacritics(search_query)
                results = [
                    f for f in results
                    if needle in strip_diacritics(f.title or '')
                    or needle in strip_diacritics(f.description)
                    or any(needle in strip_diacritics('/'.join(path)) for path in f.categoryPaths)
                ]

            return results
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Database query failed: {str(e)}",
        )

@app.get("/api/finds/nearby", response_model=List[PublicFindRecord])
async def get_finds_nearby(
    cluster: str,
    category: Optional[str] = None,
    topCategorySlug: Optional[str] = None,
    itemId: Optional[str] = None,
    tagItemIds: Optional[List[str]] = Query(default=None),
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    period: Optional[str] = None,
    periods: Optional[List[str]] = Query(default=None),
    q: Optional[str] = None,
    identificationHelpRequested: bool = False,
    current_user: Optional[AuthUser] = Depends(get_optional_current_user),
):
    """Get finds near a specific cluster"""
    try:
        _validate_filter_periods(period, periods)
        search_query = _normalize_search_query(q)
        if settings.data_source_mode == "db":
            _validate_category_item_ids(itemId, tagItemIds)
            results_data = await query_finds_nearby(
                cluster=cluster,
                category=category,
                top_category_slug=topCategorySlug,
                item_id=itemId,
                tag_item_ids=tagItemIds,
                from_date=from_date,
                to_date=to_date,
                period=period,
                periods=periods,
                search_query=search_query,
                current_user_id=current_user.user_id if current_user else None,
                identification_help_requested=identificationHelpRequested,
            )
            return [PublicFindRecord(**r) for r in results_data]
        else:
            # Mock mode
            results = [
                find
                for find in _public_records_from_mock()
                if find.clusterHash == cluster
            ]

            if category:
                results = [f for f in results if _matches_category_filter(f, category)]

            if from_date or to_date:
                results = [f for f in results if _matches_date_filter(f, from_date, to_date)]

            if period or periods:
                results = [f for f in results if _matches_period_filter(f, period, periods)]

            if identificationHelpRequested:
                results = [f for f in results if f.identificationHelpRequested]

            if search_query:
                needle = strip_diacritics(search_query)
                results = [
                    f for f in results
                    if needle in strip_diacritics(f.title or '')
                    or needle in strip_diacritics(f.description)
                    or any(needle in strip_diacritics('/'.join(path)) for path in f.categoryPaths)
                ]

            return results
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Database query failed: {str(e)}",
        )

@app.get("/api/finds/private", response_model=List[PrivateFindRecord])
async def get_private_finds(
    cluster: Optional[str] = None,
    category: Optional[str] = None,
    topCategorySlug: Optional[str] = None,
    itemId: Optional[str] = None,
    tagItemIds: Optional[List[str]] = Query(default=None),
    from_date: Optional[datetime] = None,
    to_date: Optional[datetime] = None,
    period: Optional[str] = None,
    periods: Optional[List[str]] = Query(default=None),
    q: Optional[str] = None,
    identificationHelpRequested: bool = False,
    current_user: AuthUser = Depends(get_current_user),
):
    """
    Get current user's private finds
    Requires authentication
    """
    try:
        _validate_filter_periods(period, periods)
        search_query = _normalize_search_query(q)
        effective_user_id = current_user.user_id

        if settings.data_source_mode == "db":
            _validate_category_item_ids(itemId, tagItemIds)
            results_data = await query_private_finds(
                user_id=effective_user_id,
                cluster=cluster,
                category=category,
                top_category_slug=topCategorySlug,
                item_id=itemId,
                tag_item_ids=tagItemIds,
                from_date=from_date,
                to_date=to_date,
                period=period,
                periods=periods,
                search_query=search_query,
                identification_help_requested=identificationHelpRequested,
            )
            return [PrivateFindRecord(**r) for r in results_data]
        else:
            # AUTH-TEMP: Remove dev user fallback after JWT is wired.
            results = [
                find for find in _private_records_from_mock() if find.userId == effective_user_id
            ]

            if cluster:
                results = [f for f in results if f.clusterHash == cluster]

            if category:
                results = [f for f in results if _matches_category_filter(f, category)]

            if from_date or to_date:
                results = [f for f in results if _matches_date_filter(f, from_date, to_date)]

            if period or periods:
                results = [f for f in results if _matches_period_filter(f, period, periods)]

            if identificationHelpRequested:
                results = [f for f in results if f.identificationHelpRequested]

            if search_query:
                needle = strip_diacritics(search_query)
                results = [
                    f for f in results
                    if needle in strip_diacritics(f.title or '')
                    or needle in strip_diacritics(f.description)
                    or any(needle in strip_diacritics('/'.join(path)) for path in f.categoryPaths)
                ]

            return results
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Database query failed: {str(e)}",
        )

def _validate_uuid_path(value: str) -> None:
    """Reject non-UUID ids before they reach SQL uuid casts (avoids a 500)."""
    if settings.data_source_mode != "db":
        return
    try:
        UUID(value)
    except ValueError:
        raise HTTPException(status_code=404, detail="Find not found")


_FIND_GROUP_ERROR_STATUS = {
    "group_not_found": status.HTTP_404_NOT_FOUND,
    "group_full": status.HTTP_400_BAD_REQUEST,
    "group_seq_conflict": status.HTTP_409_CONFLICT,
    "find_id_conflict": status.HTTP_409_CONFLICT,
}


def _find_group_http_error(exc: FindGroupError) -> HTTPException:
    return HTTPException(
        status_code=_FIND_GROUP_ERROR_STATUS.get(exc.code, status.HTTP_400_BAD_REQUEST),
        detail=exc.code,
    )


def _validate_captured_at(captured_at: Optional[datetime]) -> None:
    if captured_at is None:
        return
    normalized = captured_at if captured_at.tzinfo else captured_at.replace(tzinfo=timezone.utc)
    if normalized > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise HTTPException(status_code=400, detail="capturedAt must not be in the future")


@app.post("/api/finds", response_model=PrivateFindRecord, status_code=status.HTTP_201_CREATED)
async def create_find(
    request: CreateFindRequest,
    response: Response,
    current_user: AuthUser = Depends(get_current_user),
):
    """
    Create new find record
    Returns PrivateFindRecord with exact location

    Idempotent when the client sends its own id: repeating the request returns the
    existing find (200). With groupId (+ startGroup for the first find) the find joins
    a group; members inherit title, categories, date and period from the main find.
    """
    try:
        effective_user_id = current_user.user_id

        if settings.data_source_mode == "db":
            _validate_captured_at(request.capturedAt)
            if request.id is not None:
                existing_owner = await get_find_owner(request.id)
                if existing_owner is not None:
                    if existing_owner != str(effective_user_id):
                        raise HTTPException(status_code=409, detail="find_id_conflict")
                    existing = await get_find_by_id(request.id, effective_user_id)
                    if existing is None:
                        raise HTTPException(status_code=409, detail="find_id_conflict")
                    if request.groupAnchorId is not None:
                        anchor = await get_find_by_id(request.groupAnchorId, effective_user_id)
                        if (
                            anchor is None
                            or anchor.get("groupId") is None
                            or existing.get("groupId") != anchor["groupId"]
                            or request.id == request.groupAnchorId
                        ):
                            raise HTTPException(status_code=409, detail="find_id_conflict")
                    response.status_code = status.HTTP_200_OK
                    return PrivateFindRecord(**existing)

            is_group_member = request.groupAnchorId is not None or (
                request.groupId is not None and not request.startGroup
            )
            _validate_category_item_ids(request.itemId, request.tagItemIds)
            tag_item_ids = _normalize_tag_item_ids(request.tagItemIds, request.itemId)
            if not tag_item_ids and not is_group_member:
                raise HTTPException(status_code=400, detail="At least one tag item is required. Use the 'unknown' item when needed.")

            item_contexts: List[Dict[str, Any]] = []
            if tag_item_ids:
                profile = await get_user_profile(effective_user_id)
                language_code = (profile or {}).get("languageCode") or "sk"
                item_contexts = await _resolve_tag_item_contexts(
                    user_id=effective_user_id,
                    language_code=language_code,
                    tag_item_ids=tag_item_ids,
                )
            primary_item_id = (
                request.itemId or item_contexts[0]["itemId"] if item_contexts else None
            )
            if is_group_member:
                # Categories are inherited from the main find of the group.
                category_ids: List[str] = []
            else:
                derived_category_ids = [context["categoryId"] for context in item_contexts]
                category_slugs = _category_slugs_from_paths(request.categoryPaths)
                explicit_category_ids = await resolve_category_ids(
                    category_slugs,
                )
                if len(explicit_category_ids) != len(category_slugs):
                    raise HTTPException(status_code=400, detail="Invalid category path")
                category_ids = list(dict.fromkeys(explicit_category_ids + derived_category_ids))

            try:
                result_data = await insert_find(
                    user_id=effective_user_id,
                    date=request.date,
                    title=request.title,
                    description=request.description,
                    cluster_hash=request.clusterHash,
                    latitude=request.location.latitude,
                    longitude=request.location.longitude,
                    category_ids=category_ids,
                    period=request.period,
                    find_item_id=primary_item_id,
                    tag_item_ids=tag_item_ids,
                    find_id=request.id,
                    group_id=request.groupId,
                    group_anchor_id=request.groupAnchorId,
                    start_group=request.startGroup,
                    group_seq=request.groupSeq,
                    captured_at=request.capturedAt,
                    identification_help_requested=request.identificationHelpRequested,
                )
            except FindGroupError as exc:
                raise _find_group_http_error(exc)
            return PrivateFindRecord(**result_data)
        else:
            # Mock mode
            if request.groupAnchorId is not None:
                raise HTTPException(status_code=501, detail="group_anchor_not_supported")
            new_find = PrivateFindRecord(
                id=f"rec_{len(MOCK_FINDS) + 1:03d}",
                userId=effective_user_id,
                date=request.date,
                categoryPaths=request.categoryPaths or [],
                title=request.title,
                description=request.description,
                clusterHash=request.clusterHash,
                location=request.location,
                itemId=request.itemId,
                tagItemIds=_normalize_tag_item_ids(request.tagItemIds, request.itemId),
                period=request.period,
                identificationHelpRequested=request.identificationHelpRequested,
            )
            MOCK_FINDS[new_find.id] = new_find
            return new_find
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to create find: {str(e)}",
        )


@app.post("/api/finds/{find_id}/group/members", response_model=PrivateFindRecord, status_code=status.HTTP_201_CREATED)
async def create_find_group_member(
    find_id: str,
    request: CreateFindRequest,
    response: Response,
    current_user: AuthUser = Depends(get_current_user),
):
    _validate_uuid_path(find_id)
    if request.groupId is not None or request.groupAnchorId is not None or request.startGroup or request.groupSeq is not None:
        raise HTTPException(status_code=400, detail="Group is determined by the anchor find")
    request = request.model_copy(update={"groupAnchorId": find_id})
    return await create_find(request, response, current_user)

@app.get("/api/finds/{find_id}", response_model=PrivateFindRecord)
async def get_find(find_id: str, current_user: AuthUser = Depends(get_current_user)):
    """Get find by ID (if user has access)"""
    try:
        if settings.data_source_mode == "db":
            result = await get_find_by_id(find_id, current_user.user_id)
            if result is None:
                raise HTTPException(status_code=404, detail="Find not found")
            return PrivateFindRecord(**result)
        else:
            if find_id not in MOCK_FINDS:
                raise HTTPException(status_code=404, detail="Find not found")
            record = MOCK_FINDS[find_id]
            if isinstance(record, PrivateFindRecord) and record.userId == current_user.user_id:
                return record
            raise HTTPException(status_code=403, detail="Access denied")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database query failed: {str(e)}")


@app.get("/api/finds/{find_id}/group", response_model=List[GroupMemberRecord])
async def get_find_group(
    find_id: str,
    limit: int = Query(default=MAX_FIND_GROUP_SIZE, ge=1, le=MAX_FIND_GROUP_SIZE),
    offset: int = Query(default=0, ge=0),
    current_user: Optional[AuthUser] = Depends(get_optional_current_user),
):
    """List the finds of the group a find belongs to, ordered by group_seq.

    A find without a group returns just itself. Exact locations are included only
    for the owner; other users see public groups without coordinates.
    """
    try:
        _validate_uuid_path(find_id)
        if settings.data_source_mode == "db":
            members = await get_find_group_members(
                find_id,
                current_user.user_id if current_user else None,
                limit=limit,
                offset=offset,
            )
            if members is None:
                raise HTTPException(status_code=404, detail="Find not found")
            return [GroupMemberRecord(**member) for member in members]

        record = MOCK_FINDS.get(find_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Find not found")
        is_owner = current_user is not None and record.userId == current_user.user_id
        data = record.model_dump()
        if not is_owner:
            data.pop("location", None)
        return [GroupMemberRecord(**data)]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database query failed: {str(e)}")


@app.delete("/api/finds/{find_id}/group", status_code=status.HTTP_204_NO_CONTENT)
async def delete_find_group(find_id: str, current_user: AuthUser = Depends(get_current_user)):
    """Dissolve the group of a find; its members stay as separate finds."""
    try:
        _validate_uuid_path(find_id)
        if settings.data_source_mode == "db":
            dissolved = await dissolve_find_group(find_id, current_user.user_id)
            if not dissolved:
                raise HTTPException(status_code=404, detail="Find group not found")
        else:
            raise HTTPException(status_code=404, detail="Find group not found")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to dissolve group: {str(e)}")


@app.post(
    "/api/finds/{find_id}/comments",
    response_model=RecordComment,
    status_code=status.HTTP_201_CREATED,
)
async def create_find_comment(
    find_id: str,
    request: CreateCommentRequest,
    current_user: AuthUser = Depends(get_current_user),
):
    """Add a comment to a publicly visible find."""
    try:
        if settings.data_source_mode != "db":
            raise HTTPException(
                status_code=501,
                detail="Comments are only available in db mode",
            )

        comment = await insert_find_comment(
            find_id=find_id,
            user_id=current_user.user_id,
            text=request.text,
            is_misidentification_report=request.isMisidentificationReport,
        )
        if comment is None:
            raise HTTPException(status_code=404, detail="Find not found")
        return RecordComment(**comment)
    except HTTPException:
        raise
    except ValueError as exc:
        if str(exc) == "misidentification_own_find":
            raise HTTPException(
                status_code=403,
                detail="misidentification_own_find",
            ) from exc
        if str(exc) == "misidentification_already_reported":
            raise HTTPException(
                status_code=409,
                detail="misidentification_already_reported",
            ) from exc
        raise HTTPException(status_code=404, detail="Find not found")
    except Exception as e:
        if (
            getattr(e, "sqlstate", None) == "23505"
            and getattr(e, "constraint_name", None)
            == "ux_find_comments_one_report_per_user"
        ):
            raise HTTPException(
                status_code=409,
                detail="misidentification_already_reported",
            ) from e
        raise HTTPException(status_code=500, detail=f"Failed to create comment: {str(e)}")


@app.delete(
    "/api/finds/{find_id}/comments/{comment_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_find_comment_route(
    find_id: str,
    comment_id: str,
    current_user: AuthUser = Depends(get_current_user),
):
    """Soft-delete a comment by its author or the owner of its find."""
    try:
        _validate_uuid_path(find_id)
        _validate_uuid_path(comment_id)
        if settings.data_source_mode != "db":
            raise HTTPException(
                status_code=501,
                detail="Comment deletion is only available in db mode",
            )

        deleted = await delete_find_comment(
            find_id=find_id,
            comment_id=comment_id,
            user_id=current_user.user_id,
        )
        if not deleted:
            raise HTTPException(status_code=404, detail="Comment not found")
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete comment: {str(e)}")


async def _change_find_like(
    find_id: str,
    liked: bool,
    current_user: AuthUser,
) -> LikeState:
    if settings.data_source_mode != "db":
        raise HTTPException(
            status_code=501,
            detail="Likes are only available in db mode",
        )
    try:
        state = await set_find_like(
            find_id=find_id,
            user_id=current_user.user_id,
            liked=liked,
        )
        if state is None:
            raise HTTPException(status_code=404, detail="Find not found")
        return LikeState(**state)
    except ValueError as exc:
        if str(exc) == "like_own_find":
            raise HTTPException(status_code=403, detail="like_own_find") from exc
        raise


@app.put("/api/finds/{find_id}/like", response_model=LikeState)
async def like_find(
    find_id: str,
    current_user: AuthUser = Depends(get_current_user),
):
    return await _change_find_like(find_id, True, current_user)


@app.delete("/api/finds/{find_id}/like", response_model=LikeState)
async def unlike_find(
    find_id: str,
    current_user: AuthUser = Depends(get_current_user),
):
    return await _change_find_like(find_id, False, current_user)


@app.post("/api/finds/{find_id}/images/presign", response_model=PresignFindImagesResponse)
async def presign_find_images(
    find_id: str,
    request: PresignFindImagesRequest,
    current_user: AuthUser = Depends(get_current_user),
):
    """Create presigned R2 upload URLs for a user's find images."""
    if not request.imageIds:
        raise HTTPException(status_code=400, detail="At least one imageId is required")

    if len(request.imageIds) > MAX_FIND_IMAGES:
        raise HTTPException(status_code=400, detail="Too many images requested")

    try:
        if settings.data_source_mode != "db":
            raise HTTPException(status_code=501, detail="Image uploads are only available in db mode")

        existing = await get_find_by_id(find_id, current_user.user_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Find not found")

        if (
            len(existing.get("images") or []) + len(request.imageIds)
            > MAX_FIND_IMAGES
        ):
            raise HTTPException(status_code=400, detail="Too many images for this find")

        if not is_r2_configured():
            raise HTTPException(status_code=503, detail="R2 storage is not configured")

        uploads = generate_find_image_upload_plans(
            user_id=current_user.user_id,
            find_id=find_id,
            image_ids=request.imageIds,
        )
        return PresignFindImagesResponse(
            uploads=[PresignedFindImageUpload(**item) for item in uploads]
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to create upload URLs: {str(e)}")


@app.post("/api/finds/{find_id}/images", response_model=List[RecordImageRef], status_code=status.HTTP_201_CREATED)
async def attach_find_images(
    find_id: str,
    request: AttachFindImagesRequest,
    current_user: AuthUser = Depends(get_current_user),
):
    """Persist uploaded image metadata for an existing find."""
    if not request.images:
        raise HTTPException(status_code=400, detail="At least one image reference is required")

    try:
        if settings.data_source_mode != "db":
            raise HTTPException(status_code=501, detail="Image uploads are only available in db mode")

        existing = await get_find_by_id(find_id, current_user.user_id)
        if existing is None:
            raise HTTPException(status_code=404, detail="Find not found")

        if (
            len(existing.get("images") or []) + len(request.images)
            > MAX_FIND_IMAGES
        ):
            raise HTTPException(status_code=400, detail="Too many images for this find")

        if not is_r2_configured():
            raise HTTPException(status_code=503, detail="R2 storage is not configured")

        for image in request.images:
            if not image.storageRef:
                raise HTTPException(status_code=400, detail="Image storage reference is required")
            sizes = get_find_image_object_sizes(
                user_id=current_user.user_id,
                find_id=find_id,
                storage_ref=image.storageRef,
            )
            if any(size > MAX_FIND_IMAGE_SIZE_BYTES for size in sizes.values()):
                raise HTTPException(
                    status_code=413,
                    detail="Image files must be at most 10 MB",
                )

        saved = await insert_find_images(
            find_id,
            [image.model_dump() for image in request.images],
        )
        return [RecordImageRef(**item) for item in saved]
    except FindImageLimitError as e:
        raise HTTPException(status_code=400, detail="Too many images for this find") from e
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to save image metadata: {str(e)}")


@app.delete(
    "/api/finds/{find_id}/images/{image_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_find_image_route(
    find_id: str,
    image_id: str,
    current_user: AuthUser = Depends(get_current_user),
):
    """Soft-delete an image owned by the authenticated find owner and purge R2."""
    try:
        _validate_uuid_path(find_id)
        _validate_uuid_path(image_id)
        if settings.data_source_mode != "db":
            raise HTTPException(
                status_code=501,
                detail="Image deletion is only available in db mode",
            )

        image = await soft_delete_find_image(
            find_id=find_id,
            image_id=image_id,
            user_id=current_user.user_id,
        )
        if image is None:
            raise HTTPException(status_code=404, detail="Image not found")

        storage_ref = image.get("storageRef")
        if storage_ref is not None:
            if not is_r2_configured():
                raise HTTPException(
                    status_code=503,
                    detail="R2 storage is not configured for image deletion",
                )
            delete_find_image_objects(
                user_id=current_user.user_id,
                find_id=find_id,
                storage_ref=storage_ref,
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Failed to delete image %s for find %s", image_id, find_id)
        raise HTTPException(
            status_code=500,
            detail="Failed to delete image from storage",
        ) from e


@app.put("/api/finds/{find_id}", response_model=PrivateFindRecord)
async def update_find(
    find_id: str,
    request: UpdateFindRequest,
    current_user: AuthUser = Depends(get_current_user),
):
    """Update find"""
    try:
        if settings.data_source_mode == "db":
            item_context = None
            find_item_id = None
            tag_item_ids = None
            # Tag-derived categories are retained for older clients.
            category_ids = None

            if (
                request.itemId is not None
                or request.tagItemIds is not None
                or request.categoryPaths is not None
            ):
                profile = await get_user_profile(current_user.user_id)
                language_code = (profile or {}).get("languageCode") or "sk"
                item_contexts = []
                if request.itemId is not None or request.tagItemIds is not None:
                    tag_item_ids = _normalize_tag_item_ids(request.tagItemIds, request.itemId)
                    if not tag_item_ids:
                        raise HTTPException(status_code=400, detail="At least one tag item is required when updating item tags")
                    item_contexts = await _resolve_tag_item_contexts(
                        user_id=current_user.user_id,
                        language_code=language_code,
                        tag_item_ids=tag_item_ids,
                    )
                    item_context = item_contexts[0]
                    find_item_id = request.itemId or item_context["itemId"]
                derived_category_ids = [context["categoryId"] for context in item_contexts]
                category_slugs = _category_slugs_from_paths(request.categoryPaths)
                explicit_category_ids = await resolve_category_ids(
                    category_slugs,
                )
                if len(explicit_category_ids) != len(category_slugs):
                    raise HTTPException(status_code=400, detail="Invalid category path")
                category_ids = list(dict.fromkeys(explicit_category_ids + derived_category_ids))

            result = await db_update_find(
                find_id=find_id,
                user_id=current_user.user_id,
                date=request.date,
                title=request.title,
                description=request.description,
                latitude=request.location.latitude if request.location else None,
                longitude=request.location.longitude if request.location else None,
                category_ids=category_ids,
                period=request.period,
                find_item_id=find_item_id,
                tag_item_ids=tag_item_ids,
                identification_help_requested=request.identificationHelpRequested,
            )
            if result is None:
                raise HTTPException(status_code=404, detail="Find not found")
            return PrivateFindRecord(**result)
        else:
            if find_id not in MOCK_FINDS:
                raise HTTPException(status_code=404, detail="Find not found")
            existing = MOCK_FINDS[find_id]
            if not isinstance(existing, PrivateFindRecord) or existing.userId != current_user.user_id:
                raise HTTPException(status_code=403, detail="Access denied")
            updated = existing.model_copy(update={
                k: v for k, v in {
                    "date": request.date,
                    "categoryPaths": request.categoryPaths,
                    "title": request.title,
                    "description": request.description,
                    "location": request.location,
                    "itemId": request.itemId,
                    "tagItemIds": _normalize_tag_item_ids(request.tagItemIds, request.itemId) if request.itemId is not None or request.tagItemIds is not None else existing.tagItemIds,
                    "period": request.period,
                    "identificationHelpRequested": request.identificationHelpRequested,
                }.items() if v is not None
            })
            MOCK_FINDS[find_id] = updated
            return updated
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to update find: {str(e)}")

@app.delete("/api/finds/{find_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_find(find_id: str, current_user: AuthUser = Depends(get_current_user)):
    """Delete find.

    Requires authentication and ownership.
    """
    try:
        if settings.data_source_mode == "db":
            deleted = await db_delete_find(find_id, current_user.user_id)
            if not deleted:
                raise HTTPException(status_code=404, detail="Find not found")
        else:
            if find_id not in MOCK_FINDS:
                raise HTTPException(status_code=404, detail="Find not found")
            if not isinstance(MOCK_FINDS[find_id], PrivateFindRecord) or MOCK_FINDS[find_id].userId != current_user.user_id:
                raise HTTPException(status_code=403, detail="Access denied")
            del MOCK_FINDS[find_id]
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete find: {str(e)}")

# ============ ERROR HANDLERS ============

@app.exception_handler(HTTPException)
async def http_exception_handler(request: Request, exc: HTTPException):
    """Custom error response"""
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "error": exc.detail,
            "status": exc.status_code,
            "timestamp": datetime.utcnow().isoformat(),
        },
    )

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
