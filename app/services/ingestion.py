import asyncio
from functools import lru_cache
from pathlib import Path
import uuid

import docx
import pandas as pd
from pypdf import PdfReader
from sentence_transformers import SentenceTransformer
from sqlalchemy import delete, func, select

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.models import Bot, Document, DocumentChunk


settings = get_settings()
ALLOWED_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".xls", ".txt", ".csv", ".json"}


@lru_cache(maxsize=1)
def get_embedding_model() -> SentenceTransformer:
    return SentenceTransformer(settings.EMBEDDING_MODEL)


def embed_texts(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []
    model = get_embedding_model()
    vectors = model.encode(texts, normalize_embeddings=True, show_progress_bar=False)
    return [vec.tolist() for vec in vectors]


def extract_text_from_file(file_path: Path) -> list[dict]:
    """Extract text sections with lightweight metadata from supported document formats."""
    ext = file_path.suffix.lower()
    sections: list[dict] = []

    if ext == ".pdf":
        reader = PdfReader(str(file_path))
        for page_idx, page in enumerate(reader.pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                sections.append(
                    {"text": text, "metadata": {"source": file_path.name, "page": page_idx}}
                )
    elif ext == ".docx":
        doc = docx.Document(str(file_path))
        parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                row_text = " | ".join(c.text.strip() for c in row.cells if c.text.strip())
                if row_text:
                    parts.append(row_text)
        joined = "\n".join(parts).strip()
        if joined:
            sections.append({"text": joined, "metadata": {"source": file_path.name}})
    elif ext in {".xlsx", ".xls"}:
        xls = pd.ExcelFile(file_path)
        for sheet_name in xls.sheet_names:
            df = pd.read_excel(file_path, sheet_name=sheet_name)
            rows_text = []
            for idx, row in df.iterrows():
                row_str = ", ".join(
                    f"{col}: {val}" for col, val in row.items() if pd.notna(val)
                )
                if row_str.strip():
                    rows_text.append(f"Row {idx + 1}: {row_str}")
            sheet_text = f"File: {file_path.name}, Sheet: {sheet_name}\n" + "\n".join(
                rows_text
            )
            if sheet_text.strip():
                sections.append(
                    {
                        "text": sheet_text,
                        "metadata": {"source": file_path.name, "sheet": sheet_name},
                    }
                )
    elif ext in {".txt", ".csv", ".json"}:
        text = file_path.read_text(encoding="utf-8", errors="ignore").strip()
        if text:
            sections.append({"text": text, "metadata": {"source": file_path.name}})

    return sections


def chunk_text(text: str, chunk_size: int = 1000, overlap: int = 200) -> list[str]:
    """Split text into overlapping chunks preferring paragraph and sentence boundaries."""
    if len(text) <= chunk_size:
        return [text]

    chunks: list[str] = []
    start = 0
    text_len = len(text)
    while start < text_len:
        end = min(start + chunk_size, text_len)
        if end < text_len:
            # Try to break at a newline or space for cleaner chunks
            split_at = text.rfind("\n", start + chunk_size // 2, end)
            if split_at == -1:
                split_at = text.rfind(" ", start + chunk_size // 2, end)
            if split_at != -1:
                end = split_at + 1
        chunk = text[start:end].strip()
        if chunk:
            chunks.append(chunk)
        if end >= text_len:
            break
        start = max(end - overlap, start + 1)
    return chunks


async def run_bot_ingestion(bot_id: uuid.UUID) -> None:
    """Background task: process all pending/unindexed documents for a bot into Neon pgvector."""
    async with AsyncSessionLocal() as db:
        bot = await db.get(Bot, bot_id)
        if not bot:
            return

        bot.status = "indexing"
        bot.last_error = None
        await db.commit()

        try:
            docs_result = await db.execute(
                select(Document).where(Document.bot_id == bot_id)
            )
            documents = list(docs_result.scalars().all())
            if not documents:
                bot.status = "idle"
                await db.commit()
                return

            for doc in documents:
                if doc.status == "indexed":
                    continue

                doc.status = "indexing"
                doc.error_msg = None
                await db.commit()

                try:
                    file_path = Path(doc.storage_path)
                    if not file_path.exists():
                        raise FileNotFoundError(f"Uploaded file not found: {doc.filename}")

                    # Remove any stale chunks for this document before re-indexing
                    await db.execute(
                        delete(DocumentChunk).where(DocumentChunk.document_id == doc.id)
                    )

                    sections = await asyncio.to_thread(extract_text_from_file, file_path)
                    if not sections:
                        raise ValueError(
                            f"No extractable text found in '{doc.filename}'. "
                            "If this is a scanned/image-only PDF, please upload a text-based PDF, DOCX, XLSX, or TXT."
                        )
                    chunk_records: list[tuple[str, dict]] = []
                    for sec in sections:
                        for idx, piece in enumerate(chunk_text(sec["text"])):
                            meta = dict(sec["metadata"])
                            meta["chunk_index"] = idx
                            chunk_records.append((piece, meta))

                    if chunk_records:
                        texts = [c[0] for c in chunk_records]
                        embeddings = await asyncio.to_thread(embed_texts, texts)
                        for (content, meta), emb in zip(chunk_records, embeddings):
                            db.add(
                                DocumentChunk(
                                    bot_id=bot_id,
                                    document_id=doc.id,
                                    content=content,
                                    search_tsv=func.to_tsvector("english", content),
                                    embedding=emb,
                                    metadata_json=meta,
                                )
                            )

                    doc.chunk_count = len(chunk_records)
                    doc.status = "indexed"
                    await db.commit()
                except Exception as doc_err:
                    doc.status = "failed"
                    doc.error_msg = str(doc_err)
                    await db.commit()
                    raise

            bot.status = "ready"
            await db.commit()
        except Exception as err:
            bot.status = "failed"
            bot.last_error = str(err)
            await db.commit()
