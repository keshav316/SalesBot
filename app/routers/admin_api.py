"""Administrator API. Every route requires an admin session; every change is audit-logged."""

import asyncio
from datetime import datetime, timedelta, timezone
import uuid

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models import (
    ApiToken,
    AuditLog,
    Bot,
    ChatMessage,
    Document,
    DocumentChunk,
    EmailOTP,
    User,
)
from app.routers.auth_api import _send_reset_link, limiter
from app.security import (
    ADMIN_COOKIE_NAME,
    AdminPrincipal,
    admin_login_enabled,
    admin_source,
    check_admin_credentials,
    check_same_origin,
    create_admin_session_token,
    is_admin,
    require_admin,
)


router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)])
auth_router = APIRouter(prefix="/api/admin", tags=["admin-auth"])  # sign-in and sign-out (not gated)
settings = get_settings()
DAYS = 14


# ----------------------------------------------------------------------------- helpers
def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _like(term: str) -> str:
    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _page(page: int, page_size: int) -> tuple[int, int, int]:
    page = max(1, page)
    page_size = min(max(1, page_size), 100)
    return page, page_size, (page - 1) * page_size


def _client_ip(request: Request) -> str | None:
    forwarded = request.headers.get("x-forwarded-for", "").split(",")[0].strip()
    return (forwarded or (request.client.host if request.client else None)) or None


def _audit(
    db: AsyncSession,
    request: Request,
    actor: AdminPrincipal,
    action: str,
    target_type: str | None = None,
    target_id: object = None,
    detail: dict | None = None,
) -> None:
    db.add(
        AuditLog(
            actor_id=actor.id,
            actor_email=actor.email,
            action=action,
            target_type=target_type,
            target_id=str(target_id) if target_id is not None else None,
            detail=detail,
            ip_address=_client_ip(request),
        )
    )


async def _get_user(db: AsyncSession, user_id: uuid.UUID) -> User:
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")
    return user


def _user_row(u: User, bots: int = 0, keys: int = 0) -> dict:
    return {
        "id": str(u.id),
        "email": u.email,
        "full_name": u.full_name,
        "company_name": u.company_name,
        "is_verified": u.is_verified,
        "is_active": u.is_active,
        "is_admin": is_admin(u),
        "admin_source": admin_source(u),
        "created_at": _iso(u.created_at),
        "bots": bots,
        "active_keys": keys,
    }


async def _admin_count(db: AsyncSession, excluding: uuid.UUID | None = None) -> int:
    """How many working admin accounts exist (optionally not counting one user)."""
    cond = or_(User.is_admin.is_(True), func.lower(User.email).in_(settings.admin_emails or {""}))
    q = select(func.count(User.id)).where(cond, User.is_active.is_(True), User.is_verified.is_(True))
    if excluding:
        q = q.where(User.id != excluding)
    return await db.scalar(q) or 0


# ----------------------------------------------------------------------------- sign-in
class AdminLogin(BaseModel):
    id: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=1, max_length=256)


@auth_router.post("/login")
@limiter.limit("5/minute")
async def admin_login(request: Request, payload: AdminLogin, db: AsyncSession = Depends(get_db)):
    check_same_origin(request)
    if not admin_login_enabled():
        raise HTTPException(status_code=503, detail="Admin sign-in is not configured.")

    if not check_admin_credentials(payload.id, payload.password):
        await asyncio.sleep(1.0)  # slows down guessing
        # The typed ID is not recorded: people sometimes paste their password into the wrong box.
        db.add(AuditLog(actor_email="(unknown)", action="admin.login_failed", detail={"reason": "bad credentials"}, ip_address=_client_ip(request)))
        await db.commit()
        raise HTTPException(status_code=401, detail="Invalid ID or password.")

    db.add(AuditLog(actor_email=str(settings.ADMIN_ID), action="admin.login", ip_address=_client_ip(request)))
    await db.commit()
    response = JSONResponse({"ok": True, "redirect": "/admin"})
    response.set_cookie(
        key=ADMIN_COOKIE_NAME,
        value=create_admin_session_token(),
        httponly=True,
        secure=settings.normalized_website_url.startswith("https://"),
        samesite="strict",
        max_age=settings.ADMIN_SESSION_MINUTES * 60,
        path="/",
    )
    return response


@auth_router.post("/logout")
async def admin_logout(request: Request):
    check_same_origin(request)
    response = RedirectResponse(url="/admin/login", status_code=303)
    response.delete_cookie(key=ADMIN_COOKIE_NAME, path="/")
    return response


# ----------------------------------------------------------------------------- overview
def _series(rows: list, today: datetime) -> list[dict]:
    counts = {r[0].date(): r[1] for r in rows}
    days = [(today - timedelta(days=i)).date() for i in range(DAYS - 1, -1, -1)]
    return [{"date": d.isoformat(), "count": counts.get(d, 0)} for d in days]


@router.get("/stats")
async def stats(db: AsyncSession = Depends(get_db)):
    """Few, wide queries: every extra round trip to the database costs real time."""
    now = datetime.now(timezone.utc)
    since = (now - timedelta(days=DAYS - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    admin_cond = and_(
        User.is_active.is_(True),
        User.is_verified.is_(True),
        or_(User.is_admin.is_(True), func.lower(User.email).in_(settings.admin_emails or {""})),
    )

    users = (
        await db.execute(
            select(
                func.count(User.id),
                func.count(User.id).filter(User.is_verified.is_(True)),
                func.count(User.id).filter(User.is_active.is_(False)),
                func.count(User.id).filter(User.created_at >= now - timedelta(days=7)),
                func.count(User.id).filter(admin_cond),
            )
        )
    ).one()

    def count(model, *where):
        return select(func.count()).select_from(model).where(*where).scalar_subquery()

    totals = (
        await db.execute(
            select(
                count(Bot),
                count(Document),
                count(Document, Document.status == "failed"),
                select(func.coalesce(func.sum(Document.file_size), 0)).scalar_subquery(),
                count(DocumentChunk),
                count(ApiToken, ApiToken.revoked_at.is_(None)),
                count(ApiToken, ApiToken.revoked_at.is_not(None)),
                count(ChatMessage, ChatMessage.role == "user"),
                count(ChatMessage, ChatMessage.role == "user", ChatMessage.created_at >= now - timedelta(hours=24)),
            )
        )
    ).one()

    day_user = func.date_trunc("day", User.created_at)
    day_msg = func.date_trunc("day", ChatMessage.created_at)
    signups = (await db.execute(select(day_user, func.count()).where(User.created_at >= since).group_by(day_user))).all()
    messages = (await db.execute(select(day_msg, func.count()).where(ChatMessage.created_at >= since, ChatMessage.role == "user").group_by(day_msg))).all()
    bot_status = (await db.execute(select(Bot.status, func.count()).group_by(Bot.status))).all()

    return {
        "users": {"total": users[0], "verified": users[1], "suspended": users[2], "new_7d": users[3], "admins": users[4]},
        "bots": {"total": totals[0], "by_status": {s: n for s, n in bot_status}},
        "documents": {"total": totals[1], "failed": totals[2], "bytes": int(totals[3])},
        "chunks": totals[4],
        "api_keys": {"active": totals[5], "revoked": totals[6]},
        "questions": {"total": totals[7], "last_24h": totals[8]},
        "signups_by_day": _series(signups, now),
        "questions_by_day": _series(messages, now),
    }


# ----------------------------------------------------------------------------- users
@router.get("/users")
async def list_users(
    q: str = Query("", max_length=100),
    filter: str = Query("all", pattern="^(all|active|suspended|admin|unverified)$"),
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
):
    page, page_size, offset = _page(page, page_size)
    where = []
    if q.strip():
        pat = _like(q.strip())
        where.append(or_(User.email.ilike(pat, escape="\\"), User.full_name.ilike(pat, escape="\\"), User.company_name.ilike(pat, escape="\\")))
    if filter == "active":
        where.append(User.is_active.is_(True))
    elif filter == "suspended":
        where.append(User.is_active.is_(False))
    elif filter == "unverified":
        where.append(User.is_verified.is_(False))
    elif filter == "admin":
        where.append(or_(User.is_admin.is_(True), func.lower(User.email).in_(settings.admin_emails or {""})))

    total = await db.scalar(select(func.count(User.id)).where(*where)) or 0
    bots = select(func.count(Bot.id)).where(Bot.user_id == User.id).correlate(User).scalar_subquery()
    keys = select(func.count(ApiToken.id)).where(ApiToken.user_id == User.id, ApiToken.revoked_at.is_(None)).correlate(User).scalar_subquery()
    rows = (await db.execute(select(User, bots, keys).where(*where).order_by(User.created_at.desc()).limit(page_size).offset(offset))).all()
    return {
        "items": [_user_row(u, b, k) for u, b, k in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.get("/users/{user_id}")
async def user_detail(user_id: uuid.UUID, db: AsyncSession = Depends(get_db)):
    user = await _get_user(db, user_id)
    docs = select(func.count(Document.id)).where(Document.bot_id == Bot.id).correlate(Bot).scalar_subquery()
    chunks = select(func.count(DocumentChunk.id)).where(DocumentChunk.bot_id == Bot.id).correlate(Bot).scalar_subquery()
    bots = (await db.execute(select(Bot, docs, chunks).where(Bot.user_id == user.id).order_by(Bot.created_at.desc()))).all()
    tokens = (await db.execute(select(ApiToken).where(ApiToken.user_id == user.id).order_by(ApiToken.created_at.desc()))).scalars().all()
    return {
        "user": _user_row(user, len(bots), sum(1 for t in tokens if not t.revoked_at)),
        "bots": [
            {"id": str(b.id), "name": b.name, "status": b.status, "documents": d, "chunks": c, "created_at": _iso(b.created_at)}
            for b, d, c in bots
        ],
        "keys": [
            {"id": str(t.id), "name": t.name, "prefix": t.token_prefix, "last_used_at": _iso(t.last_used_at), "revoked_at": _iso(t.revoked_at)}
            for t in tokens
        ],
    }


@router.post("/users/{user_id}/suspend")
async def suspend_user(user_id: uuid.UUID, request: Request, admin: AdminPrincipal = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    user = await _get_user(db, user_id)
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="You cannot suspend your own account.")
    if is_admin(user):
        raise HTTPException(status_code=400, detail="Remove admin access before suspending this account.")
    user.is_active = False
    _audit(db, request, admin, "user.suspend", "user", user.id, {"email": user.email})
    await db.commit()
    return {"ok": True}


@router.post("/users/{user_id}/activate")
async def activate_user(user_id: uuid.UUID, request: Request, admin: AdminPrincipal = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    user = await _get_user(db, user_id)
    user.is_active = True
    _audit(db, request, admin, "user.activate", "user", user.id, {"email": user.email})
    await db.commit()
    return {"ok": True}


@router.post("/users/{user_id}/promote")
async def promote_user(user_id: uuid.UUID, request: Request, admin: AdminPrincipal = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    user = await _get_user(db, user_id)
    if not user.is_verified or not user.is_active:
        raise HTTPException(status_code=400, detail="Only verified, active accounts can become admins.")
    user.is_admin = True
    _audit(db, request, admin, "user.promote", "user", user.id, {"email": user.email})
    await db.commit()
    return {"ok": True}


@router.post("/users/{user_id}/demote")
async def demote_user(user_id: uuid.UUID, request: Request, admin: AdminPrincipal = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    user = await _get_user(db, user_id)
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="You cannot remove your own admin access.")
    if admin_source(user) == "env":
        raise HTTPException(status_code=400, detail="This admin is set in ADMIN_EMAILS. Remove them there instead.")
    if user.is_admin and await _admin_count(db, excluding=user.id) < 1:
        raise HTTPException(status_code=400, detail="At least one admin must remain.")
    user.is_admin = False
    _audit(db, request, admin, "user.demote", "user", user.id, {"email": user.email})
    await db.commit()
    return {"ok": True}


@router.post("/users/{user_id}/send-reset")
async def send_reset(user_id: uuid.UUID, request: Request, background_tasks: BackgroundTasks, admin: AdminPrincipal = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    user = await _get_user(db, user_id)
    if not settings.BREVO_API_KEY or not settings.BREVO_FROM_EMAIL:
        raise HTTPException(status_code=503, detail="Email is not configured.")
    background_tasks.add_task(_send_reset_link, user.email)
    _audit(db, request, admin, "user.send_reset", "user", user.id, {"email": user.email})
    await db.commit()
    return {"ok": True, "message": f"Reset link sent to {user.email} (limited to 3 per hour)."}


@router.delete("/users/{user_id}")
async def delete_user(
    user_id: uuid.UUID,
    request: Request,
    confirm: str = Query("", max_length=255),
    admin: AdminPrincipal = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    user = await _get_user(db, user_id)
    if user.id == admin.id:
        raise HTTPException(status_code=400, detail="You cannot delete your own account.")
    if is_admin(user):
        raise HTTPException(status_code=400, detail="Remove admin access before deleting this account.")
    if confirm.strip().lower() != user.email.lower():
        raise HTTPException(status_code=400, detail="Type the account's email address to confirm.")

    detail = {"email": user.email, "company": user.company_name}
    # The database removes the user's bots, documents, chunks, keys and chats (ON DELETE CASCADE).
    await db.execute(delete(EmailOTP).where(EmailOTP.email == user.email))
    await db.execute(delete(User).where(User.id == user.id))
    _audit(db, request, admin, "user.delete", "user", user_id, detail)
    await db.commit()
    return {"ok": True}


# ----------------------------------------------------------------------------- bots
@router.get("/bots")
async def list_bots(q: str = Query("", max_length=100), page: int = 1, page_size: int = 20, db: AsyncSession = Depends(get_db)):
    page, page_size, offset = _page(page, page_size)
    where = []
    if q.strip():
        pat = _like(q.strip())
        where.append(or_(Bot.name.ilike(pat, escape="\\"), User.email.ilike(pat, escape="\\"), User.company_name.ilike(pat, escape="\\")))
    total = await db.scalar(select(func.count(Bot.id)).join(User, User.id == Bot.user_id).where(*where)) or 0
    docs = select(func.count(Document.id)).where(Document.bot_id == Bot.id).correlate(Bot).scalar_subquery()
    chunks = select(func.count(DocumentChunk.id)).where(DocumentChunk.bot_id == Bot.id).correlate(Bot).scalar_subquery()
    keys = select(func.count(ApiToken.id)).where(ApiToken.bot_id == Bot.id, ApiToken.revoked_at.is_(None)).correlate(Bot).scalar_subquery()
    asked = select(func.count(ChatMessage.id)).where(ChatMessage.bot_id == Bot.id, ChatMessage.role == "user").correlate(Bot).scalar_subquery()
    rows = (
        await db.execute(
            select(Bot, User.email, User.company_name, docs, chunks, keys, asked)
            .join(User, User.id == Bot.user_id)
            .where(*where)
            .order_by(Bot.created_at.desc())
            .limit(page_size)
            .offset(offset)
        )
    ).all()
    return {
        "items": [
            {"id": str(b.id), "name": b.name, "status": b.status, "last_error": b.last_error, "owner_email": email, "company": company,
             "documents": d, "chunks": c, "active_keys": k, "questions": n, "created_at": _iso(b.created_at)}
            for b, email, company, d, c, k, n in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


# ----------------------------------------------------------------------------- api keys
@router.get("/keys")
async def list_keys(
    q: str = Query("", max_length=100),
    state: str = Query("all", pattern="^(all|active|revoked)$"),
    page: int = 1,
    page_size: int = 20,
    db: AsyncSession = Depends(get_db),
):
    page, page_size, offset = _page(page, page_size)
    where = []
    if q.strip():
        pat = _like(q.strip())
        where.append(or_(ApiToken.name.ilike(pat, escape="\\"), User.email.ilike(pat, escape="\\"), Bot.name.ilike(pat, escape="\\")))
    if state == "active":
        where.append(ApiToken.revoked_at.is_(None))
    elif state == "revoked":
        where.append(ApiToken.revoked_at.is_not(None))
    base = select(ApiToken).join(Bot, Bot.id == ApiToken.bot_id).join(User, User.id == ApiToken.user_id)
    total = await db.scalar(select(func.count()).select_from(base.where(*where).subquery())) or 0
    rows = (
        await db.execute(
            select(ApiToken, Bot.name, User.email)
            .join(Bot, Bot.id == ApiToken.bot_id)
            .join(User, User.id == ApiToken.user_id)
            .where(*where)
            .order_by(ApiToken.created_at.desc())
            .limit(page_size)
            .offset(offset)
        )
    ).all()
    return {
        "items": [
            {"id": str(t.id), "name": t.name, "prefix": t.token_prefix, "bot": bot_name, "owner_email": email,
             "last_used_at": _iso(t.last_used_at), "revoked_at": _iso(t.revoked_at), "created_at": _iso(t.created_at)}
            for t, bot_name, email in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


@router.post("/keys/{token_id}/revoke")
async def revoke_key(token_id: uuid.UUID, request: Request, admin: AdminPrincipal = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    token = await db.get(ApiToken, token_id)
    if not token:
        raise HTTPException(status_code=404, detail="API key not found.")
    if token.revoked_at:
        return {"ok": True}
    token.revoked_at = datetime.now(timezone.utc)
    _audit(db, request, admin, "key.revoke", "api_key", token.id, {"name": token.name, "prefix": token.token_prefix})
    await db.commit()
    return {"ok": True}


# ----------------------------------------------------------------------------- audit log
@router.get("/audit")
async def audit_log(
    q: str = Query("", max_length=100),
    page: int = 1,
    page_size: int = 25,
    db: AsyncSession = Depends(get_db),
):
    page, page_size, offset = _page(page, page_size)
    where = []
    if q.strip():
        pat = _like(q.strip())
        where.append(or_(AuditLog.action.ilike(pat, escape="\\"), AuditLog.actor_email.ilike(pat, escape="\\"), AuditLog.target_id.ilike(pat, escape="\\")))
    total = await db.scalar(select(func.count(AuditLog.id)).where(*where)) or 0
    rows = (await db.execute(select(AuditLog).where(*where).order_by(AuditLog.created_at.desc()).limit(page_size).offset(offset))).scalars().all()
    return {
        "items": [
            {"id": str(a.id), "actor_email": a.actor_email, "action": a.action, "target_type": a.target_type,
             "target_id": a.target_id, "detail": a.detail, "ip_address": a.ip_address, "created_at": _iso(a.created_at)}
            for a in rows
        ],
        "total": total,
        "page": page,
        "page_size": page_size,
    }
