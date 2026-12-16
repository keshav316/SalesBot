from datetime import datetime, timedelta, timezone
from dataclasses import dataclass
import hashlib
import hmac
import secrets
import uuid

from fastapi import Depends, HTTPException, Request, status
from urllib.parse import urlparse
import jwt
from pwdlib import PasswordHash
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.database import get_db
from app.models import User


settings = get_settings()
password_hasher = PasswordHash.recommended()
SESSION_COOKIE_NAME = "salesforge_session"


def hash_password(password: str) -> str:
    return password_hasher.hash(password)


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return password_hasher.verify(plain_password, hashed_password)


def password_fingerprint(password_hash: str) -> str:
    """Changes whenever the password does, which invalidates older sessions."""
    return hmac.new(
        settings.SECRET_KEY.encode("utf-8"), password_hash.encode("utf-8"), hashlib.sha256
    ).hexdigest()[:16]


def create_session_token(user_id: uuid.UUID, email: str, password_hash: str) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": str(user_id),
        "email": email,
        "pwv": password_fingerprint(password_hash),
        "iat": now,
        "exp": now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def decode_session_token(token: str) -> dict | None:
    try:
        return jwt.decode(
            token, settings.SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
        )
    except jwt.PyJWTError:
        return None


def hash_api_token(raw_token: str) -> str:
    salted = f"{settings.TOKEN_HASH_PEPPER}:{raw_token}".encode("utf-8")
    return hashlib.sha256(salted).hexdigest()


def generate_api_token() -> tuple[str, str, str]:
    """Generate (raw_token, display_prefix, sha256_hash)."""
    raw_token = f"sb_live_{secrets.token_urlsafe(32)}"
    prefix = f"{raw_token[:16]}..."
    token_hash = hash_api_token(raw_token)
    return raw_token, prefix, token_hash


async def get_optional_user(
    request: Request, db: AsyncSession = Depends(get_db)
) -> User | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    payload = decode_session_token(token)
    if not payload or "sub" not in payload:
        return None
    try:
        user_uuid = uuid.UUID(payload["sub"])
    except ValueError:
        return None
    result = await db.execute(select(User).where(User.id == user_uuid, User.is_active.is_(True)))
    user = result.scalar_one_or_none()
    if not user or not hmac.compare_digest(
        str(payload.get("pwv", "")), password_fingerprint(user.password_hash)
    ):
        return None
    return user


def is_admin(user: User) -> bool:
    """Admins are accounts flagged in the database, or listed in ADMIN_EMAILS."""
    return bool(
        user.is_active
        and user.is_verified
        and (user.is_admin or user.email.lower() in settings.admin_emails)
    )


def admin_source(user: User) -> str | None:
    if user.email.lower() in settings.admin_emails:
        return "env"
    return "db" if user.is_admin else None


async def get_current_user(
    user: User | None = Depends(get_optional_user),
) -> User:
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    return user


_SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
ADMIN_COOKIE_NAME = "salesforge_admin"


@dataclass(frozen=True)
class AdminPrincipal:
    """Who is acting in the admin console: the env-credential admin (id None) or an admin user."""

    id: uuid.UUID | None
    email: str


def admin_login_enabled() -> bool:
    return bool(settings.ADMIN_ID and (settings.ADMIN_PASSWORD or settings.ADMIN_PASSWORD_HASH))


def check_admin_credentials(admin_id: str, password: str) -> bool:
    """Constant-time check of the configured admin ID and password."""
    if not admin_login_enabled():
        return False
    id_ok = hmac.compare_digest(admin_id.strip().encode(), (settings.ADMIN_ID or "").strip().encode())
    if settings.ADMIN_PASSWORD_HASH:
        try:
            pw_ok = verify_password(password, settings.ADMIN_PASSWORD_HASH)
        except Exception:
            pw_ok = False
    else:
        pw_ok = hmac.compare_digest(password.encode(), (settings.ADMIN_PASSWORD or "").encode())
    return id_ok and pw_ok


def _admin_credential_fingerprint() -> str:
    secret = settings.ADMIN_PASSWORD_HASH or settings.ADMIN_PASSWORD or ""
    return hmac.new(settings.SECRET_KEY.encode(), f"admin:{settings.ADMIN_ID}:{secret}".encode(), hashlib.sha256).hexdigest()[:16]


def create_admin_session_token() -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": settings.ADMIN_ID,
        "role": "admin",
        "cv": _admin_credential_fingerprint(),  # changing the credentials signs everyone out
        "iat": now,
        "exp": now + timedelta(minutes=settings.ADMIN_SESSION_MINUTES),
    }
    return jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)


def admin_from_cookie(request: Request) -> AdminPrincipal | None:
    token = request.cookies.get(ADMIN_COOKIE_NAME)
    if not token or not admin_login_enabled():
        return None
    try:
        payload = jwt.decode(token, settings.SECRET_KEY, algorithms=[settings.JWT_ALGORITHM])
    except jwt.PyJWTError:
        return None
    if payload.get("role") != "admin" or not hmac.compare_digest(str(payload.get("cv", "")), _admin_credential_fingerprint()):
        return None
    return AdminPrincipal(id=None, email=str(settings.ADMIN_ID))


def current_admin(request: Request, user: User | None) -> AdminPrincipal | None:
    principal = admin_from_cookie(request)
    if principal:
        return principal
    if user and is_admin(user):
        return AdminPrincipal(id=user.id, email=user.email)
    return None


def check_same_origin(request: Request) -> None:
    """CSRF defence on top of SameSite: refuse state-changing requests that came from another site."""
    if request.method in _SAFE_METHODS:
        return
    if request.headers.get("sec-fetch-site", "same-origin") not in {"same-origin", "none"}:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-site request blocked.")
    origin = request.headers.get("origin")
    if origin:
        allowed = {urlparse(settings.normalized_website_url).netloc, request.headers.get("host", "")}
        if urlparse(origin).netloc not in allowed:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Cross-site request blocked.")


async def require_admin(
    request: Request, user: User | None = Depends(get_optional_user)
) -> AdminPrincipal:
    """Gate for every admin API route."""
    principal = current_admin(request, user)
    if not principal:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Admin sign-in required.")
    check_same_origin(request)
    return principal
