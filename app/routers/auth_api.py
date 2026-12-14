from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel, EmailStr, Field
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models import Bot, EmailOTP, User
from app.security import (
    SESSION_COOKIE_NAME,
    create_session_token,
    hash_password,
    verify_password,
)
from app.services.email import generate_otp_code, hash_otp_code, send_otp_email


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

    if settings.RESEND_API_KEY:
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
        # If Resend rejects (e.g. unverified sender domain in test mode), surface clear message
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=err or "Failed to send verification email via Resend.",
        )

    # Fallback if RESEND_API_KEY is not set
    user.is_verified = True
    await db.commit()
    token = create_session_token(user.id, user.email)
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

    token = create_session_token(user.id, user.email)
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
    if not user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="User not found.")

    user.is_verified = True
    await db.commit()

    token = create_session_token(user.id, user.email)
    response = JSONResponse({"ok": True, "redirect": "/dashboard"})
    _set_auth_cookie(response, token)
    return response


@router.post("/logout")
async def logout():
    response = RedirectResponse(url="/", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return response
