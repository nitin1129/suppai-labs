import asyncio
import contextlib
import logging
from contextlib import asynccontextmanager
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.middleware.cors import CORSMiddleware

from app.config import get_settings
from app.db import ensure_indexes, get_db
from app.routers import admin, applications, auth, lab, lab_settings, member, payments
from app.security import verify_signature
from app.services import jobs
from app.services.storage import get_storage

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@asynccontextmanager
async def lifespan(_: FastAPI):
    db = get_db()
    await ensure_indexes(db)
    task = asyncio.create_task(jobs.run_forever(db)) if get_settings().run_background_jobs else None
    yield
    if task:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="SuppAI Labs API", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_settings().cors_origin_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

for r in (applications.router, admin.router, admin.orders_router, auth.router, lab.router, lab_settings.router,
          member.router, payments.router):
    app.include_router(r)


@app.get("/health", tags=["Meta"])
async def health():
    try:
        await get_db().command("ping")
    except Exception:  # noqa: BLE001
        raise HTTPException(503, "Database unreachable")
    return {"ok": True}


@app.get("/files/{key:path}", include_in_schema=False)
async def stored_file(key: str, e: int = Query(...), s: str = Query(...)):
    """Serves stored files, only through a valid, unexpired signed link."""
    if not verify_signature(key, e, s):
        raise HTTPException(403, "Link is invalid or has expired")
    try:
        f = await get_storage().read(key)
    except FileNotFoundError:
        raise HTTPException(404, "File not found")
    ascii_name = "".join(c for c in (f.filename or "file") if c.isalnum() or c in "._- ")[:100] or "file"
    return Response(
        f.data,
        media_type=f.content_type,
        headers={
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f"inline; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(f.filename or 'file')}",
        },
    )
