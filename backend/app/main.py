import asyncio
import os
import sqlite3
from contextlib import asynccontextmanager, closing

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse

from .agent.router import router as agent_router
from .aws import WorkshopCredentialsError
from .config import ai_mode, load_config, project_path
from .cards.router import router as cards_router
from .cases.router import router as cases_router
from .core import db, seed
from .demo.router import router as demo_router
from .events import router as events_router, watch_cooldowns
from .governance.router import router as governance_router
from .llm import OpenAICredentialsError
from .verify.router import router as verify_router

load_config()
database_path = project_path(os.getenv("SQLITE_PATH", ".cache/data/demo.sqlite3"))


def check_database() -> None:
    with closing(sqlite3.connect(database_path)) as connection:
        connection.execute("SELECT 1").fetchone()


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.ai_mode = ai_mode()
    with closing(db.connect()) as conn:
        conn.execute("BEGIN IMMEDIATE")
        with conn:
            if conn.execute("SELECT 1 FROM customers LIMIT 1").fetchone() is None:
                seed.reset(conn)
    worker = asyncio.create_task(watch_cooldowns())
    try:
        yield
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)


app = FastAPI(title="防詐守門網銀 Agent", lifespan=lifespan)
app.include_router(agent_router)


@app.exception_handler(WorkshopCredentialsError)
async def credentials_error(request: Request, error: WorkshopCredentialsError):
    return JSONResponse(status_code=503, content={"detail": str(error), "error": "aws_credentials"})


@app.exception_handler(OpenAICredentialsError)
async def openai_credentials_error(request: Request, error: OpenAICredentialsError):
    return JSONResponse(status_code=503, content={"error": "openai_credentials"})


@app.get("/health")
def health():
    try:
        check_database()
    except sqlite3.Error as error:
        raise HTTPException(status_code=503, detail="SQLite unavailable") from error
    return {"status": "ok", "sqlite": "ok", "ai_mode": app.state.ai_mode}


app.include_router(cards_router)
app.include_router(verify_router)
app.include_router(demo_router)
app.include_router(cases_router)
app.include_router(events_router)
app.include_router(governance_router)
