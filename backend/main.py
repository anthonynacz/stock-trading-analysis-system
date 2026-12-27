"""EdgeFlow API entrypoint."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from api.desk_routes import router as desk_router
from api.quant_routes import router as quant_router
from api.routes import router
from db.init_db import init_db
from services.scheduler import start_scheduler, shutdown_scheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    datefmt="%H:%M:%S",
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    # Pre-load FinBERT in a thread so it's ready before the first pipeline run
    import asyncio
    from utils.finbert import preload
    asyncio.get_event_loop().run_in_executor(None, preload)
    start_scheduler()
    yield
    shutdown_scheduler()


app = FastAPI(
    title="EdgeFlow API",
    version="1.0.0",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:3000", "http://localhost:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(router)
app.include_router(quant_router)
app.include_router(desk_router)


@app.get("/")
async def root():
    return {"message": "EdgeFlow API", "docs": "/docs"}
