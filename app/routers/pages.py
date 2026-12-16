import json
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import BASE_DIR, get_settings
from app.database import get_db
from app.models import ApiToken, Bot, ChatMessage, Document, DocumentChunk, User
from app.security import admin_login_enabled, current_admin, get_optional_user, is_admin


router = APIRouter(tags=["pages"])
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
settings = get_settings()


@router.get("/", response_class=HTMLResponse)
async def home_page(
    request: Request, user: User | None = Depends(get_optional_user)
):
    return templates.TemplateResponse(
        request,
        "home.html",
        {
            "user": user,
            "app_name": settings.APP_NAME,
            "website_url": settings.normalized_website_url,
        },
    )


@router.get("/docs/api", response_class=HTMLResponse)
async def api_docs_page(
    request: Request, user: User | None = Depends(get_optional_user)
):
    return templates.TemplateResponse(
        request,
        "api_docs.html",
        {
            "user": user,
            "app_name": settings.APP_NAME,
            "website_url": settings.normalized_website_url,
        },
    )


@router.get("/login", response_class=HTMLResponse)
async def login_page(
    request: Request, user: User | None = Depends(get_optional_user)
):
    if user:
        return RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse(
        request, "login.html", {"app_name": settings.APP_NAME}
    )


@router.get("/admin", response_class=HTMLResponse)
async def admin_page(request: Request, user: User | None = Depends(get_optional_user)):
    principal = current_admin(request, user)
    if not principal:
        return RedirectResponse(url="/admin/login", status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse(
        request, "admin.html", {"app_name": settings.APP_NAME, "admin_email": principal.email}
    )


@router.get("/admin/login", response_class=HTMLResponse)
async def admin_login_page(request: Request, user: User | None = Depends(get_optional_user)):
    if current_admin(request, user):
        return RedirectResponse(url="/admin", status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse(
        request,
        "admin_login.html",
        {"app_name": settings.APP_NAME, "configured": admin_login_enabled()},
    )


@router.get("/forgot-password", response_class=HTMLResponse)
async def forgot_password_page(request: Request):
    return templates.TemplateResponse(
        request, "forgot_password.html", {"app_name": settings.APP_NAME}
    )


@router.get("/reset-password", response_class=HTMLResponse)
async def reset_password_page(request: Request):
    return templates.TemplateResponse(
        request,
        "reset_password.html",
        {"app_name": settings.APP_NAME},
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/register", response_class=HTMLResponse)
async def register_page(
    request: Request, user: User | None = Depends(get_optional_user)
):
    if user:
        return RedirectResponse(url="/dashboard", status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse(
        request, "register.html", {"app_name": settings.APP_NAME}
    )


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard_page(
    request: Request,
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    if not user:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    bots_res = await db.execute(
        select(Bot).where(Bot.user_id == user.id).order_by(Bot.created_at.asc())
    )
    bots = list(bots_res.scalars().all())
    if not bots:
        default_bot = Bot(
            user_id=user.id,
            name=f"{user.company_name} Sales Bot",
            description="Primary AI sales assistant trained on company product documents.",
        )
        db.add(default_bot)
        await db.commit()
        await db.refresh(default_bot)
        bots = [default_bot]

    active_bot = bots[0]
    docs_res = await db.execute(
        select(Document).where(Document.bot_id == active_bot.id).order_by(Document.created_at.desc())
    )
    docs = docs_res.scalars().all()
    tokens_res = await db.execute(
        select(ApiToken).where(ApiToken.bot_id == active_bot.id).order_by(ApiToken.created_at.desc())
    )
    tokens = tokens_res.scalars().all()

    initial_status = {
        "bot": {
            "id": str(active_bot.id),
            "name": active_bot.name,
            "status": active_bot.status,
            "last_error": active_bot.last_error,
        },
        "documents": [
            {
                "id": str(d.id),
                "filename": d.filename,
                "file_size": d.file_size,
                "chunk_count": d.chunk_count,
                "status": d.status,
                "error_msg": d.error_msg,
                "created_at": d.created_at.isoformat(),
            }
            for d in docs
        ],
        "tokens": [
            {
                "id": str(t.id),
                "name": t.name,
                "token_prefix": t.token_prefix,
                "last_used_at": t.last_used_at.isoformat() if t.last_used_at else None,
                "revoked_at": t.revoked_at.isoformat() if t.revoked_at else None,
                "created_at": t.created_at.isoformat(),
            }
            for t in tokens
        ],
    }

    return templates.TemplateResponse(
        request,
        "dashboard.html",
        {
            "user": user,
            "app_name": settings.APP_NAME,
            "website_url": settings.normalized_website_url,
            "is_admin": is_admin(user),
            "bots": bots,
            "active_bot": active_bot,
            "initial_status_json": json.dumps(initial_status),
        },
    )


@router.get("/bot/{bot_id}/test", response_class=HTMLResponse)
async def test_bot_page(
    bot_id: uuid.UUID,
    request: Request,
    token_id: uuid.UUID | None = Query(default=None),
    user: User | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
):
    if not user:
        return RedirectResponse(url="/login", status_code=status.HTTP_302_FOUND)

    bot = await db.get(Bot, bot_id)
    if not bot or bot.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bot not found.")

    token_row = None
    if token_id:
        token_row = await db.get(ApiToken, token_id)
        if token_row and token_row.bot_id != bot.id:
            token_row = None

    doc_count = await db.scalar(
        select(func.count(Document.id)).where(
            Document.bot_id == bot.id, Document.status == "indexed"
        )
    )
    chunk_count = await db.scalar(
        select(func.count(DocumentChunk.id)).where(DocumentChunk.bot_id == bot.id)
    )

    session_id = f"test-{token_id}" if token_id else "default-test"
    hist_res = await db.execute(
        select(ChatMessage)
        .where(ChatMessage.bot_id == bot.id, ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.asc())
        .limit(50)
    )
    chat_history = hist_res.scalars().all()

    return templates.TemplateResponse(
        request,
        "test_bot.html",
        {
            "user": user,
            "app_name": settings.APP_NAME,
            "bot": bot,
            "token": token_row,
            "session_id": session_id,
            "doc_count": doc_count or 0,
            "chunk_count": chunk_count or 0,
            "chat_history": chat_history,
        },
    )
