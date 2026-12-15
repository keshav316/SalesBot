from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import secrets
import uuid

from fastapi import Depends, HTTPException, Request, status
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


async def get_current_user(
    user: User | None = Depends(get_optional_user),
) -> User:
    if not user:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    return user
