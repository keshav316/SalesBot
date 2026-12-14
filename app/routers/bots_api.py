from datetime import datetime, timezone
from pathlib import Path
import uuid

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
    status,
)
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import STORAGE_DIR, get_settings
from app.database import get_db
from app.models import ApiToken, Bot, ChatMessage, Document, DocumentChunk, User
from app.security import generate_api_token, get_current_user
from app.services.ingestion import ALLOWED_EXTENSIONS, run_bot_ingestion
from app.services.rag import stream_bot_reply


router = APIRouter(prefix="/api/bots", tags=["bots"])
settings = get_settings()


class CreateBotPayload(BaseModel):
    name: str = Field(min_length=2, max_length=120)
    description: str | None = Field(default=None, max_length=500)


class CreateTokenPayload(BaseModel):
    name: str = Field(min_length=2, max_length=120)


async def _get_owned_bot(
    bot_id: uuid.UUID, user: User, db: AsyncSession
) -> Bot:
    bot = await db.get(Bot, bot_id)
    if not bot or bot.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Bot not found.")
    return bot


@router.get("")
async def list_bots(
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    res = await db.execute(
        select(Bot).where(Bot.user_id == user.id).order_by(Bot.created_at.asc())
    )
    bots = res.scalars().all()
    return [
        {
            "id": str(b.id),
            "name": b.name,
            "description": b.description,
            "status": b.status,
            "created_at": b.created_at.isoformat(),
        }
        for b in bots
    ]


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_bot(
    payload: CreateBotPayload,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    bot = Bot(
        user_id=user.id,
        name=payload.name.strip(),
        description=(payload.description or "").strip() or None,
    )
    db.add(bot)
    await db.commit()
    await db.refresh(bot)
    return {"id": str(bot.id), "name": bot.name, "status": bot.status}


@router.post("/{bot_id}/documents", status_code=status.HTTP_201_CREATED)
async def upload_documents(
    bot_id: uuid.UUID,
    files: list[UploadFile] = File(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    bot = await _get_owned_bot(bot_id, user, db)
    bot_dir = STORAGE_DIR / str(bot.id)
    bot_dir.mkdir(parents=True, exist_ok=True)

    max_bytes = settings.MAX_UPLOAD_MB * 1024 * 1024
    created_docs = []

    for upload in files:
        filename = Path(upload.filename or "document").name
        ext = Path(filename).suffix.lower()
        if ext not in ALLOWED_EXTENSIONS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Unsupported file type '{ext}'. Allowed: {', '.join(sorted(ALLOWED_EXTENSIONS))}",
            )

        content = await upload.read()
        if len(content) == 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"File '{filename}' is empty.",
            )
        if len(content) > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=f"File '{filename}' exceeds {settings.MAX_UPLOAD_MB} MB limit.",
            )

        unique_name = f"{uuid.uuid4().hex}_{filename}"
        dest_path = bot_dir / unique_name
        dest_path.write_bytes(content)

        doc = Document(
            bot_id=bot.id,
            filename=filename,
            file_size=len(content),
            mime_type=upload.content_type or "application/octet-stream",
            storage_path=str(dest_path),
            status="uploaded",
        )
        db.add(doc)
        created_docs.append(doc)

    await db.commit()
    return {
        "uploaded": [
            {"id": str(d.id), "filename": d.filename, "file_size": d.file_size, "status": d.status}
            for d in created_docs
        ]
    }


@router.delete("/{bot_id}/documents/{doc_id}")
async def delete_document(
    bot_id: uuid.UUID,
    doc_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    bot = await _get_owned_bot(bot_id, user, db)
    doc = await db.get(Document, doc_id)
    if not doc or doc.bot_id != bot_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")

    path = Path(doc.storage_path)
    if path.exists():
        path.unlink(missing_ok=True)

    # Explicitly bulk-delete vector chunks & document row from Neon to free storage immediately
    chunk_del = await db.execute(
        delete(DocumentChunk).where(DocumentChunk.document_id == doc_id)
    )
    await db.execute(delete(Document).where(Document.id == doc_id))

    remaining = await db.execute(
        select(Document.id).where(Document.bot_id == bot_id, Document.status == "indexed").limit(1)
    )
    if not remaining.scalar_one_or_none():
        bot.status = "idle"

    await db.commit()
    return {"ok": True, "deleted_chunks": chunk_del.rowcount or 0}


@router.post("/{bot_id}/run")
async def run_vector_build(
    bot_id: uuid.UUID,
    background_tasks: BackgroundTasks,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    bot = await _get_owned_bot(bot_id, user, db)
    docs_res = await db.execute(select(Document).where(Document.bot_id == bot.id))
    docs = docs_res.scalars().all()
    if not docs:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Please upload at least one document before clicking Run.",
        )

    bot.status = "indexing"
    bot.last_error = None
    await db.commit()

    background_tasks.add_task(run_bot_ingestion, bot.id)
    return {"ok": True, "status": "indexing"}


@router.get("/{bot_id}/status")
async def get_bot_status(
    bot_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    bot = await _get_owned_bot(bot_id, user, db)
    docs_res = await db.execute(
        select(Document).where(Document.bot_id == bot.id).order_by(Document.created_at.desc())
    )
    docs = docs_res.scalars().all()
    tokens_res = await db.execute(
        select(ApiToken).where(ApiToken.bot_id == bot.id).order_by(ApiToken.created_at.desc())
    )
    tokens = tokens_res.scalars().all()

    return {
        "bot": {
            "id": str(bot.id),
            "name": bot.name,
            "status": bot.status,
            "last_error": bot.last_error,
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


@router.post("/{bot_id}/tokens", status_code=status.HTTP_201_CREATED)
async def create_token(
    bot_id: uuid.UUID,
    payload: CreateTokenPayload,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    bot = await _get_owned_bot(bot_id, user, db)
    raw_token, prefix, token_hash = generate_api_token()

    token_row = ApiToken(
        bot_id=bot.id,
        user_id=user.id,
        name=payload.name.strip(),
        token_prefix=prefix,
        token_hash=token_hash,
    )
    db.add(token_row)
    await db.commit()
    await db.refresh(token_row)

    api_endpoint = f"{settings.normalized_website_url}/api/v1/chat/stream"
    return {
        "id": str(token_row.id),
        "name": token_row.name,
        "token_prefix": token_row.token_prefix,
        "raw_token": raw_token,
        "created_at": token_row.created_at.isoformat(),
        "test_url": f"/bot/{bot.id}/test?token_id={token_row.id}",
        "api_endpoint": api_endpoint,
    }


@router.delete("/{bot_id}/tokens/{token_id}")
async def revoke_token(
    bot_id: uuid.UUID,
    token_id: uuid.UUID,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _get_owned_bot(bot_id, user, db)
    token_row = await db.get(ApiToken, token_id)
    if not token_row or token_row.bot_id != bot_id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Token not found.")

    token_row.revoked_at = datetime.now(timezone.utc)
    await db.commit()
    return {"ok": True}


@router.post("/{bot_id}/test/stream")
async def stream_test_chat(
    bot_id: uuid.UUID,
    user_input: str = Form(...),
    session_id: str = Form("default-test"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    bot = await _get_owned_bot(bot_id, user, db)
    query = user_input.strip()
    if not query:
        raise HTTPException(status_code=400, detail="Message cannot be empty.")

    async def event_gen():
        async for chunk in stream_bot_reply(db, bot, session_id, query):
            yield chunk

    return StreamingResponse(event_gen(), media_type="text/plain; charset=utf-8")


@router.post("/{bot_id}/test/clear")
async def clear_test_chat(
    bot_id: uuid.UUID,
    session_id: str = Form("default-test"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    await _get_owned_bot(bot_id, user, db)
    await db.execute(
        delete(ChatMessage).where(
            ChatMessage.bot_id == bot_id, ChatMessage.session_id == session_id
        )
    )
    await db.commit()
    return {"ok": True}
