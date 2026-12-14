import asyncio
from contextlib import asynccontextmanager
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from app.config import BASE_DIR, get_settings
from app.database import init_db
from app.routers import auth_api, bots_api, pages, public_api
from app.services.ingestion import get_embedding_model


logger = logging.getLogger("salesforge")
settings = get_settings()


@asynccontextmanager
async def lifespan(app: FastAPI):
    try:
        await init_db()
        logger.info("Neon PostgreSQL + pgvector initialized successfully.")
    except Exception as exc:
        logger.warning("Neon DB initialization deferred/failed at startup: %s", exc)
    # Warm up SentenceTransformer in background so first chat query has zero cold-start lag
    asyncio.create_task(asyncio.to_thread(get_embedding_model))
    yield


app = FastAPI(
    title=settings.APP_NAME,
    description=settings.APP_TAGLINE,
    version="2.0.0",
    lifespan=lifespan,
)

# Rate limiter setup
app.state.limiter = auth_api.limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# Allow external company websites to call /api/v1/chat/stream
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")

app.include_router(pages.router)
app.include_router(auth_api.router)
app.include_router(bots_api.router)
app.include_router(public_api.router)


@app.get("/health")
async def health_check():
    return {"status": "ok", "app": settings.APP_NAME, "website_url": settings.normalized_website_url}
