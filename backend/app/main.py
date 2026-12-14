from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi import Request
from uuid import uuid4
from time import monotonic
from collections import defaultdict, deque
from fastapi.responses import JSONResponse

from app.api.routes import router, auth_router
from app.core.config import settings
from app.integrations.telegram.bot import start_polling, stop_polling, telegram_router
from app.integrations.whatsapp.webhook import router as whatsapp_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    await start_polling()
    yield
    await stop_polling()


app = FastAPI(title=settings.app_name, version="1.0.0", lifespan=lifespan)
_rate_buckets = defaultdict(deque)

@app.middleware("http")
async def api_rate_limit(request: Request, call_next):
    # Conservative in-process guard for a single instance. A distributed deployment
    # should add a gateway/API-rate-limit policy as well.
    if request.url.path.startswith(settings.api_prefix):
        key = request.client.host if request.client else "unknown"
        now = monotonic(); bucket = _rate_buckets[key]
        while bucket and now - bucket[0] > 60: bucket.popleft()
        if len(bucket) >= settings.rate_limit_per_minute:
            return JSONResponse({"detail":"Rate limit exceeded. Please retry shortly."}, status_code=429)
        bucket.append(now)
    return await call_next(request)
@app.middleware("http")
async def request_context(request: Request, call_next):
    request_id = request.headers.get("X-Request-ID") or str(uuid4())
    response = await call_next(request)
    response.headers["X-Request-ID"] = request_id
    return response

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
app.include_router(auth_router, prefix=settings.api_prefix)
app.include_router(router, prefix=settings.api_prefix)
app.include_router(telegram_router, prefix=settings.api_prefix)
app.include_router(whatsapp_router, prefix=settings.api_prefix)


@app.get("/")
def root():
    return {"name": settings.app_name, "docs": "/docs", "api": "/api/health"}
