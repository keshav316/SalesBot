from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field, model_validator
from slowapi import Limiter
from slowapi.util import get_remote_address
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models import ApiToken, Bot, User
from app.security import hash_api_token
from app.services.rag import answer_bot_json, stream_bot_reply


router = APIRouter(prefix="/api/v1", tags=["public-api"])
limiter = Limiter(key_func=get_remote_address)


class PublicChatRequest(BaseModel):
    question: str | None = Field(default=None, min_length=1, max_length=4000)
    message: str | None = Field(default=None, min_length=1, max_length=4000)
    session_id: str = Field(default="web-visitor", min_length=1, max_length=120)

    @model_validator(mode="after")
    def ensure_query(self):
        text = (self.question or self.message or "").strip()
        if not text:
            raise ValueError("Either 'question' or 'message' is required.")
        self.question = text
        return self


async def _authenticate_token(
    authorization: str | None, db: AsyncSession
) -> tuple[ApiToken, Bot]:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization: Bearer <token> header.",
        )

    raw_token = authorization[len("Bearer ") :].strip()
    token_hash = hash_api_token(raw_token)

    res = await db.execute(
        select(ApiToken).where(
            ApiToken.token_hash == token_hash, ApiToken.revoked_at.is_(None)
        )
    )
    token_row = res.scalar_one_or_none()
    if not token_row:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API token.",
        )

    bot = await db.get(Bot, token_row.bot_id)
    if not bot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Associated bot workspace not found.",
        )

    owner = await db.get(User, bot.user_id)
    if not owner or not owner.is_active:  # suspended accounts' keys stop working
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked API token.",
        )

    token_row.last_used_at = datetime.now(timezone.utc)
    await db.commit()
    return token_row, bot


@router.post("/chat")
@limiter.limit("60/minute")
async def public_chat_json(
    request: Request,
    payload: PublicChatRequest,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Standard JSON-in / JSON-out endpoint for company websites and backend integrations."""
    _, bot = await _authenticate_token(authorization, db)
    result = await answer_bot_json(
        db, bot, payload.session_id, payload.question or ""
    )
    return JSONResponse(result)


@router.post("/chat/stream")
@limiter.limit("60/minute")
async def public_chat_stream(
    request: Request,
    payload: PublicChatRequest,
    authorization: str | None = Header(default=None),
    db: AsyncSession = Depends(get_db),
):
    """Public streaming endpoint for real-time typing UIs authenticated via Bearer API token."""
    _, bot = await _authenticate_token(authorization, db)

    async def event_gen():
        async for chunk in stream_bot_reply(
            db, bot, payload.session_id, payload.question or ""
        ):
            yield chunk

    return StreamingResponse(event_gen(), media_type="text/plain; charset=utf-8")
