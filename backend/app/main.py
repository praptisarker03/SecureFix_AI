import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.api.v1.router import api_router
from app.services import source_store

log = logging.getLogger(__name__)
PURGE_EVERY_SECONDS = 60 * 60


async def purge_expired_sources() -> None:
    """Delete uploaded source past its retention time, at startup and then every hour."""
    while True:
        try:
            deleted = await asyncio.to_thread(source_store.purge_expired)
            if deleted:
                log.info("Deleted %d expired scan source folder(s)", deleted)
        except Exception:
            log.exception("Could not purge expired scan sources")
        await asyncio.sleep(PURGE_EVERY_SECONDS)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(purge_expired_sources())
    try:
        yield
    finally:
        task.cancel()


app = FastAPI(
    title=settings.PROJECT_NAME,
    lifespan=lifespan,
    openapi_url=f"{settings.API_V1_STR}/openapi.json",
    docs_url="/docs",
    redoc_url="/redoc",
)

# Let the frontend call the API from the browser
if settings.BACKEND_CORS_ORIGINS:
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.BACKEND_CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

app.include_router(api_router, prefix=settings.API_V1_STR)


@app.get("/")
def root():
    return {
        "message": "Welcome to SecureFix AI API",
        "docs": "/docs",
        "health": f"{settings.API_V1_STR}/health",
    }
