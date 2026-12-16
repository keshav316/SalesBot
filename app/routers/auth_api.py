from datetime import datetime, timedelta, timezone
import logging
import secrets

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, EmailStr, Field
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import AsyncSessionLocal, get_db
from app.models import Bot, EmailOTP, User
from app.security import (
    SESSION_COOKIE_NAME,
    create_session_token,
    hash_password,
    verify_password,
)
from app.services.email import (
    generate_otp_code,
    hash_otp_code,
    send_otp_email,
    send_password_changed_email,
    send_password_reset_email,
)


router = APIRouter(prefix="/api/auth", tags=["auth"])
limiter = Limiter(key_func=get_remote_address)
settings = get_settings()


class RegisterPayload(BaseModel):
    full_name: str = Field(min_length=2, max_length=120)
    company_name: str = Field(min_length=2, max_length=150)
    email: EmailStr
    password: str = Field(min_length=8, max_length=128)


class LoginPayload(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=128)


class SendOtpPayload(BaseModel):
    email: EmailStr
    purpose: str = Field(default="login", pattern="^(login|register)$")


class VerifyOtpPayload(BaseModel):
    email: EmailStr
    code: str = Field(min_length=6, max_length=6)
    purpose: str = Field(default="login", pattern="^(login|register)$")


def _set_auth_cookie(response: JSONResponse, token: str) -> None:
    is_https = settings.normalized_website_url.startswith("https://")
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        httponly=True,
        secure=is_https,
        samesite="lax",
        max_age=settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60,
        path="/",
    )


async def _issue_and_send_otp(
    db: AsyncSession, email: str, purpose: str
) -> tuple[bool, str | None]:
    code = generate_otp_code()
    otp = EmailOTP(
        email=email,
        purpose=purpose,
        code_hash=hash_otp_code(email, purpose, code),
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=10),
    )
    db.add(otp)
    await db.commit()
    return await send_otp_email(email, code, purpose=purpose)


@router.post("/register")
@limiter.limit("10/minute")
async def register(
    request: Request, payload: RegisterPayload, db: AsyncSession = Depends(get_db)
):
    email_norm = payload.email.strip().lower()
    existing = await db.execute(select(User).where(User.email == email_norm))
    if existing.scalar_one_or_none():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    user = User(
        email=email_norm,
        full_name=payload.full_name.strip(),
        company_name=payload.company_name.strip(),
        password_hash=hash_password(payload.password),
        is_verified=False,
    )
    db.add(user)
    await db.flush()

    default_bot = Bot(
        user_id=user.id,
        name=f"{user.company_name} Sales Bot",
        description="Primary AI sales assistant trained on company product documents.",
    )
    db.add(default_bot)
    await db.commit()

    if settings.BREVO_API_KEY:
        sent, err = await _issue_and_send_otp(db, email_norm, "register")
        if sent:
            return JSONResponse(
                {
                    "ok": True,
                    "requires_otp": True,
                    "email": email_norm,
                    "purpose": "register",
                    "message": "Verification code sent to your email.",
                },
                status_code=status.HTTP_201_CREATED,
            )
        # If Brevo rejects (e.g. unverified sender or blocked IP), surface a message
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=err or "Failed to send verification email via Brevo.",
        )

    # Fallback if BREVO_API_KEY is not set
    user.is_verified = True
    await db.commit()
    token = create_session_token(user.id, user.email, user.password_hash)
    response = JSONResponse(
        {"ok": True, "requires_otp": False, "redirect": "/dashboard"},
        status_code=status.HTTP_201_CREATED,
    )
    _set_auth_cookie(response, token)
    return response


@router.post("/login")
@limiter.limit("15/minute")
async def login(
    request: Request, payload: LoginPayload, db: AsyncSession = Depends(get_db)
):
    email_norm = payload.email.strip().lower()
    result = await db.execute(select(User).where(User.email == email_norm))
    user = result.scalar_one_or_none()
    if not user or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )
    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This account has been suspended. Please contact support.",
        )

    token = create_session_token(user.id, user.email, user.password_hash)
    response = JSONResponse(
        {"ok": True, "requires_otp": False, "redirect": "/dashboard"}
    )
    _set_auth_cookie(response, token)
    return response


@router.post("/send-otp")
@limiter.limit("6/minute")
async def send_otp(
    request: Request, payload: SendOtpPayload, db: AsyncSession = Depends(get_db)
):
    email_norm = payload.email.strip().lower()
    result = await db.execute(select(User).where(User.email == email_norm))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No account found for this email.",
        )

    sent, err = await _issue_and_send_otp(db, email_norm, payload.purpose)
    if not sent:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=err or "Failed to send verification code.",
        )
    return {"ok": True, "message": "Verification code sent."}


@router.post("/verify-otp")
@limiter.limit("15/minute")
async def verify_otp(
    request: Request, payload: VerifyOtpPayload, db: AsyncSession = Depends(get_db)
):
    email_norm = payload.email.strip().lower()
    now = datetime.now(timezone.utc)

    otp_res = await db.execute(
        select(EmailOTP)
        .where(
            EmailOTP.email == email_norm,
            EmailOTP.purpose == payload.purpose,
            EmailOTP.consumed_at.is_(None),
        )
        .order_by(EmailOTP.created_at.desc())
        .limit(1)
    )
    otp_row = otp_res.scalar_one_or_none()
    if not otp_row or otp_row.expires_at < now:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification code expired or not found. Please request a new one.",
        )
    if otp_row.attempts >= 5:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed attempts. Please request a new code.",
        )

    expected_hash = hash_otp_code(email_norm, payload.purpose, payload.code.strip())
    if otp_row.code_hash != expected_hash:
        otp_row.attempts += 1
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect verification code.",
        )

    otp_row.consumed_at = now
    user_res = await db.execute(select(User).where(User.email == email_norm))
    user = user_res.scalar_one_or_none()
    if not user or not user.is_active:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    user.is_verified = True
    await db.commit()

    token = create_session_token(user.id, user.email, user.password_hash)
    response = JSONResponse({"ok": True, "redirect": "/dashboard"})
    _set_auth_cookie(response, token)
    return response


RESET_TOKEN_MINUTES = 30
RESET_EMAILS_PER_HOUR = 3
logger = logging.getLogger("salesforge")


class ForgotPasswordPayload(BaseModel):
    email: EmailStr


class ResetPasswordPayload(BaseModel):
    token: str = Field(min_length=20, max_length=200)
    password: str = Field(min_length=8, max_length=128)


def _hash_reset_token(token: str) -> str:
    return hash_otp_code("", "reset", token)


async def _send_reset_link(email: str) -> None:
    """Runs after the response, so timing does not reveal whether the account exists."""
    async with AsyncSessionLocal() as db:
        user = await db.scalar(
            select(User).where(User.email == email, User.is_active.is_(True))
        )
        if not user:
            return

        now = datetime.now(timezone.utc)
        recent = await db.scalar(
            select(func.count(EmailOTP.id)).where(
                EmailOTP.email == email,
                EmailOTP.purpose == "reset",
                EmailOTP.created_at > now - timedelta(hours=1),
            )
        )
        if recent >= RESET_EMAILS_PER_HOUR:
            return

        # Only the newest link works.
        await db.execute(
            update(EmailOTP)
            .where(
                EmailOTP.email == email,
                EmailOTP.purpose == "reset",
                EmailOTP.consumed_at.is_(None),
            )
            .values(consumed_at=now)
        )
        token = secrets.token_urlsafe(32)
        db.add(
            EmailOTP(
                email=email,
                purpose="reset",
                code_hash=_hash_reset_token(token),
                expires_at=now + timedelta(minutes=RESET_TOKEN_MINUTES),
            )
        )
        await db.commit()

    # The token sits after "#", which browsers never send to servers or their logs.
    link = f"{settings.normalized_website_url}/reset-password#token={token}"
    sent, err = await send_password_reset_email(email, link, RESET_TOKEN_MINUTES)
    if not sent:
        logger.error("Password reset email was not sent: %s", err)


@router.post("/forgot-password")
@limiter.limit("5/minute")
async def forgot_password(
    request: Request, payload: ForgotPasswordPayload, background_tasks: BackgroundTasks
):
    if not settings.BREVO_API_KEY or not settings.BREVO_FROM_EMAIL:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Password reset email is not configured.",
        )
    background_tasks.add_task(_send_reset_link, payload.email.strip().lower())
    return {
        "ok": True,
        "message": "If an account exists for that email, we have sent a reset link.",
    }


@router.post("/reset-password")
@limiter.limit("10/minute")
async def reset_password(
    request: Request,
    payload: ResetPasswordPayload,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    invalid = HTTPException(
        status_code=status.HTTP_400_BAD_REQUEST,
        detail="This reset link is invalid or has expired. Please request a new one.",
    )
    now = datetime.now(timezone.utc)
    # Claim the token in one statement so it cannot be used twice.
    email = await db.scalar(
        update(EmailOTP)
        .where(
            EmailOTP.code_hash == _hash_reset_token(payload.token),
            EmailOTP.purpose == "reset",
            EmailOTP.consumed_at.is_(None),
            EmailOTP.expires_at > now,
        )
        .values(consumed_at=now)
        .returning(EmailOTP.email)
    )
    if not email:
        raise invalid
    user = await db.scalar(
        select(User).where(User.email == email, User.is_active.is_(True))
    )
    if not user:
        raise invalid

    user.password_hash = hash_password(payload.password)
    user.is_verified = True  # the link proved control of the mailbox
    # Cancel any other outstanding codes for this account.
    await db.execute(
        update(EmailOTP)
        .where(EmailOTP.email == email, EmailOTP.consumed_at.is_(None))
        .values(consumed_at=now)
    )
    await db.commit()

    background_tasks.add_task(send_password_changed_email, email)
    response = JSONResponse({"ok": True, "redirect": "/login?reset=success"})
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return response


@router.post("/logout")
async def logout():
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return response
