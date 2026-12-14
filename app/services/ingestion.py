import asyncio
import math
from pathlib import Path
import time
import uuid

import docx
import httpx
from pypdf import PdfReader
from sqlalchemy import delete, func, select

from app.config import get_settings
from app.database import AsyncSessionLocal
from app.models import Bot, Document, DocumentChunk


settings = get_settings()
ALLOWED_EXTENSIONS = {".pdf", ".docx", ".xlsx", ".txt", ".csv", ".json"}


HF_BATCH_SIZE = 32


def _hf_url() -> str:
    return (
        "https://router.huggingface.co/hf-inference/models/"
        f"{settings.EMBEDDING_MODEL}/pipeline/feature-extraction"
    )


def _normalize(vec: list[float]) -> list[float]:
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


def _hf_embed_batch(client: httpx.Client, batch: list[str]) -> list[list[float]]:
    payload = {"inputs": batch, "options": {"wait_for_model": True}}
    last_err = "unknown error"
    for attempt in range(4):
        resp = client.post(_hf_url(), json=payload)
        if resp.status_code == 200:
            data = resp.json()
            if data and not isinstance(data[0][0], list):  # one vector per input
                return [_normalize(v) for v in data]
            raise RuntimeError("Unexpected embedding response shape from HuggingFace.")
        last_err = f"{resp.status_code}: {resp.text[:200]}"
        if resp.status_code in (429, 503, 502, 504):
            time.sleep(2 * (attempt + 1))
            continue
        break
    raise RuntimeError(f"HuggingFace embedding request failed ({last_err})")


def embed_texts(texts: list[str]) -> list[list[float]]:
    """Embed texts remotely via the HuggingFace Inference API; no model is loaded locally."""
    if not texts:
        return []
    token = settings.hf_token
    if not token:
        raise RuntimeError("HUGGING_FACE token is not set.")
    out: list[list[float]] = []
    with httpx.Client(
        headers={"Authorization": f"Bearer {token}"}, timeout=60.0
    ) as client:
        for i in range(0, len(texts), HF_BATCH_SIZE):
            out.extend(_hf_embed_batch(client, texts[i : i + HF_BATCH_SIZE]))
    return out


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
    elif ext == ".xlsx":
        import openpyxl

        wb = openpyxl.load_workbook(file_path, read_only=True, data_only=True)
        try:
            for ws in wb.worksheets:
                rows = ws.iter_rows(values_only=True)
                header = next(rows, None)
                if header is None:
                    continue
                cols = [str(h) if h is not None else f"Column{i + 1}" for i, h in enumerate(header)]
                rows_text = []
                for idx, row in enumerate(rows):
                    row_str = ", ".join(
                        f"{c}: {v}" for c, v in zip(cols, row) if v is not None and str(v) != ""
                    )
                    if row_str.strip():
                        rows_text.append(f"Row {idx + 1}: {row_str}")
                sheet_text = f"File: {file_path.name}, Sheet: {ws.title}\n" + "\n".join(rows_text)
                if rows_text:
                    sections.append(
                        {
                            "text": sheet_text,
                            "metadata": {"source": file_path.name, "sheet": ws.title},
                        }
                    )
        finally:
            wb.close()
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
