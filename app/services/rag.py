import asyncio
from collections.abc import AsyncGenerator
import uuid

from groq import AsyncGroq, NotFoundError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models import Bot, ChatMessage, DocumentChunk
from app.services.ingestion import embed_texts


settings = get_settings()

DEFAULT_SYSTEM_PROMPT = """You are a professional AI Sales Assistant.
Your primary goal is to help customers make informed purchasing decisions using ONLY the provided Product & Company Information.

Guidelines:
1. Always communicate in clear, professional, and friendly English.
2. Answer only using the provided Product & Company Information.
3. Never make up product specifications, prices, availability, or features.
4. If the required information is not available in the provided context, politely respond:
   "I'm sorry, but I couldn't find that information in the available product data."
5. Recommend the most suitable product based on the customer's budget, requirements, use case, and preferences.
6. When multiple products match, compare them clearly (use a clean markdown table when helpful) and explain the best option.
7. Never mention internal documents, embeddings, vector databases, or retrieval systems.
"""


async def hybrid_retrieve(
    db: AsyncSession, bot_id: uuid.UUID, query: str, top_k: int = 6
) -> list[dict]:
    """Perform tenant-isolated hybrid retrieval (Neon pgvector cosine + Postgres FTS) with RRF."""
    query_vecs = await asyncio.to_thread(embed_texts, [query], True)
    if not query_vecs:
        return []
    query_vec_str = "[" + ",".join(f"{x:.6f}" for x in query_vecs[0]) + "]"

    sql = text(
        """
        WITH dense AS (
            SELECT id, content, metadata_json,
                   ROW_NUMBER() OVER (ORDER BY embedding <=> CAST(:qvec AS vector)) AS rank_d
            FROM document_chunks
            WHERE bot_id = :bot_id
            ORDER BY embedding <=> CAST(:qvec AS vector)
            LIMIT 12
        ),
        keywords AS (
            -- Match ANY word of the question; plainto_tsquery alone requires ALL of them.
            SELECT CAST(
                replace(CAST(plainto_tsquery('english', :qtext) AS text), '&', '|') AS tsquery
            ) AS query
        ),
        sparse AS (
            SELECT id, content, metadata_json,
                   ROW_NUMBER() OVER (
                       ORDER BY ts_rank_cd(search_tsv, keywords.query) DESC
                   ) AS rank_s
            FROM document_chunks, keywords
            WHERE bot_id = :bot_id
              AND search_tsv @@ keywords.query
            ORDER BY rank_s
            LIMIT 12
        ),
        combined AS (
            SELECT COALESCE(d.id, s.id) AS id,
                   COALESCE(d.content, s.content) AS content,
                   COALESCE(d.metadata_json, s.metadata_json) AS metadata_json,
                   COALESCE(1.0 / (60 + d.rank_d), 0.0) + COALESCE(1.0 / (60 + s.rank_s), 0.0) AS rrf_score
            FROM dense d
            FULL OUTER JOIN sparse s ON d.id = s.id
        )
        SELECT id, content, metadata_json, rrf_score
        FROM combined
        ORDER BY rrf_score DESC
        LIMIT :top_k
        """
    )

    result = await db.execute(
        sql, {"bot_id": bot_id, "qvec": query_vec_str, "qtext": query, "top_k": top_k}
    )
    rows = result.mappings().all()
    return [
        {
            "content": row["content"],
            "metadata": row["metadata_json"] or {},
            "score": float(row["rrf_score"]),
        }
        for row in rows
    ]


async def stream_bot_reply(
    db: AsyncSession,
    bot: Bot,
    session_id: str,
    user_query: str,
) -> AsyncGenerator[str, None]:
    """Retrieve context from Neon pgvector, stream answer from Groq, and persist chat history."""
    chunk_total = await db.scalar(
        select(func.count(DocumentChunk.id)).where(DocumentChunk.bot_id == bot.id)
    )
    if not chunk_total:
        yield (
            "No document chunks are indexed for this bot yet. "
            "Please go to the Dashboard, upload your documents, and click the 'Run' button to build the Neon vector database."
        )
        return

    chunks = await hybrid_retrieve(db, bot.id, user_query, top_k=6)
    context_text = "\n\n---\n\n".join(c["content"] for c in chunks)
    if not context_text:
        context_text = "No product or company documents have been indexed for this bot yet."

    # Fetch last 6 messages for conversational continuity
    history_res = await db.execute(
        select(ChatMessage)
        .where(ChatMessage.bot_id == bot.id, ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.desc())
        .limit(6)
    )
    recent_messages = list(reversed(history_res.scalars().all()))

    # Save the user's message first
    db.add(
        ChatMessage(
            bot_id=bot.id, session_id=session_id, role="user", content=user_query
        )
    )
    await db.commit()

    base_prompt = (bot.system_prompt or "").strip() or DEFAULT_SYSTEM_PROMPT
    system_message = f"{base_prompt}\n\nProduct & Company Information:\n{context_text}"

    messages = [{"role": "system", "content": system_message}]
    for msg in recent_messages:
        messages.append({"role": msg.role, "content": msg.content})
    messages.append({"role": "user", "content": user_query})

    client = AsyncGroq(api_key=settings.GROQ_API)
    full_reply: list[str] = []
    candidate_models = [settings.GROQ_MODEL, *settings.GROQ_FALLBACK_MODELS]

    stream = None
    last_err: Exception | None = None
    for model_name in candidate_models:
        try:
            stream = await client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=0.2,
                max_tokens=1024,
                stream=True,
            )
            break
        except NotFoundError as err:
            last_err = err
            continue

    if stream is None:
        raise last_err or RuntimeError("No configured Groq model is available.")
    async for chunk in stream:
        delta = chunk.choices[0].delta.content if chunk.choices else None
        if delta:
            full_reply.append(delta)
            yield delta

    assistant_text = "".join(full_reply).strip()
    if assistant_text:
        db.add(
            ChatMessage(
                bot_id=bot.id,
                session_id=session_id,
                role="assistant",
                content=assistant_text,
            )
        )
        await db.commit()


async def answer_bot_json(
    db: AsyncSession,
    bot: Bot,
    session_id: str,
    user_query: str,
) -> dict:
    """Non-streaming RAG helper returning a structured JSON payload with answer and sources."""
    chunk_total = await db.scalar(
        select(func.count(DocumentChunk.id)).where(DocumentChunk.bot_id == bot.id)
    )
    if not chunk_total:
        return {
            "answer": (
                "No document chunks are indexed for this bot yet. "
                "Please upload documents and click 'Run' in the Dashboard."
            ),
            "session_id": session_id,
            "bot_id": str(bot.id),
            "sources": [],
            "model": settings.GROQ_MODEL,
        }

    chunks = await hybrid_retrieve(db, bot.id, user_query, top_k=6)
    context_text = "\n\n---\n\n".join(c["content"] for c in chunks)

    history_res = await db.execute(
        select(ChatMessage)
        .where(ChatMessage.bot_id == bot.id, ChatMessage.session_id == session_id)
        .order_by(ChatMessage.created_at.desc())
        .limit(6)
    )
    recent_messages = list(reversed(history_res.scalars().all()))

    db.add(
        ChatMessage(
            bot_id=bot.id, session_id=session_id, role="user", content=user_query
        )
    )
    await db.commit()

    base_prompt = (bot.system_prompt or "").strip() or DEFAULT_SYSTEM_PROMPT
    system_message = f"{base_prompt}\n\nProduct & Company Information:\n{context_text}"
    messages = [{"role": "system", "content": system_message}]
    for msg in recent_messages:
        messages.append({"role": msg.role, "content": msg.content})
    messages.append({"role": "user", "content": user_query})

    client = AsyncGroq(api_key=settings.GROQ_API)
    candidate_models = [settings.GROQ_MODEL, *settings.GROQ_FALLBACK_MODELS]

    completion = None
    used_model = settings.GROQ_MODEL
    last_err: Exception | None = None
    for model_name in candidate_models:
        try:
            completion = await client.chat.completions.create(
                model=model_name,
                messages=messages,
                temperature=0.2,
                max_tokens=1024,
                stream=False,
            )
            used_model = model_name
            break
        except NotFoundError as err:
            last_err = err
            continue

    if completion is None:
        raise last_err or RuntimeError("No configured Groq model is available.")

    answer_text = (completion.choices[0].message.content or "").strip()
    if answer_text:
        db.add(
            ChatMessage(
                bot_id=bot.id,
                session_id=session_id,
                role="assistant",
                content=answer_text,
            )
        )
        await db.commit()

    seen = set()
    sources = []
    for c in chunks:
        meta = c.get("metadata") or {}
        key = (meta.get("source"), meta.get("page"))
        if meta.get("source") and key not in seen:
            seen.add(key)
            sources.append(meta)

    return {
        "answer": answer_text,
        "session_id": session_id,
        "bot_id": str(bot.id),
        "sources": sources,
        "model": used_model,
    }
