import logging
import asyncio
import os
import sys
from contextlib import suppress
from contextlib import asynccontextmanager
from collections.abc import AsyncIterator

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.encoders import jsonable_encoder
from sqlalchemy.exc import SQLAlchemyError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api.mail_routes import router as mail_router
from app.api.routes import router
from app.api.auth_routes import router as auth_router
from app.api.admin_routes import router as admin_router
from app.api.billing_routes import router as billing_router
from app.api.tool_routes import router as tool_router
from app.api.vault_routes import router as vault_router
from app.api.workspace_routes import router as workspace_router
from app.api.sku_routes import router as sku_router
from app.api.catalogue_routes import router as catalogue_router
from app.api.label_studio_routes import router as label_studio_router
from app.api.contribution_routes import admin_router as contribution_admin_router
from app.api.contribution_routes import router as contribution_router
from app.config import get_settings
from app.db import init_db

settings = get_settings()
logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger(__name__)


async def supervise_recovery():
    while True:
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable, "-m", "app.recovery", "--watch", "--limit", "20",
            )
            logger.info("Recovery worker started pid=%s", process.pid)
            await process.wait()
            logger.warning("Recovery worker exited code=%s; restarting", process.returncode)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Recovery worker could not start")
        finally:
            if process is not None and process.returncode is None:
                process.terminate()
                try:
                    await asyncio.wait_for(process.wait(), timeout=10)
                except asyncio.TimeoutError:
                    process.kill()
                    await process.wait()
        await asyncio.sleep(10800)


async def maintain_funnel_retention():
    from datetime import timedelta
    from app.db import SessionLocal
    from app.models import utcnow
    from app.funnel import prune_expired_events
    def prune():
        with SessionLocal() as session:prune_expired_events(session,utcnow()-timedelta(days=90))
    while True:
        try:await asyncio.to_thread(prune)
        except Exception:logger.warning("Aggregate analytics retention pass failed")
        await asyncio.sleep(21600)


async def send_requested_free_notices(exclude_name: str) -> None:
    from app.tools.send_free_upgrade_notices import run

    try:
        await asyncio.to_thread(run, send=True, exclude_name=exclude_name)
    except Exception as exc:
        logger.error("Free upgrade catch-up could not complete: %s", type(exc).__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncIterator[None]:
    if settings.auto_create_tables:
        init_db()
    recovery_task = (
        asyncio.create_task(supervise_recovery())
        if settings.recovery_enabled and settings.recovery_worker_enabled else None
    )
    retention_task=asyncio.create_task(maintain_funnel_retention()) if settings.app_env!="test" else None
    exclude_name = os.getenv("FREE_UPGRADE_BACKFILL_EXCLUDE_NAME", "").strip()
    backfill = (
        asyncio.create_task(send_requested_free_notices(exclude_name))
        if settings.app_env == "production" and exclude_name else None
    )
    try:
        yield
    finally:
        if backfill is not None:
            backfill.cancel()
            with suppress(asyncio.CancelledError):
                await backfill
        if retention_task is not None:
            retention_task.cancel()
            with suppress(asyncio.CancelledError):await retention_task
        if recovery_task is not None:
            recovery_task.cancel()
            with suppress(asyncio.CancelledError):
                await recovery_task


app = FastAPI(
    title=settings.app_name,
    version="1.0.0",
    description="Local-database product lookup by validated GTIN.",
    debug=False,
    lifespan=lifespan,
)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=settings.trusted_hosts,
)
from app.workspace_body_limit import WorkspaceBodyLimitMiddleware
app.add_middleware(WorkspaceBodyLimitMiddleware,max_bytes=(settings.workspace_upload_bytes*4//3)+1_000_000)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.effective_cors_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Accept", "Authorization", "X-API-Key"],
    expose_headers=["X-Service-Category", "X-Service-Quota-Limit", "X-Service-Quota-Remaining", "X-Service-Quota-Period", "X-Enrichment-Matched", "Content-Disposition"],
)
from app.recovery_admin import router as recovery_admin_router
app.include_router(recovery_admin_router)
app.include_router(router)
app.include_router(auth_router)
app.include_router(admin_router)
app.include_router(mail_router)
app.include_router(billing_router)
app.include_router(tool_router)
app.include_router(vault_router)
app.include_router(workspace_router)
app.include_router(sku_router)
app.include_router(catalogue_router)
app.include_router(label_studio_router)
from app.api.inventory_routes import router as inventory_router
app.include_router(inventory_router)
from app.api.auditor_routes import router as auditor_router
app.include_router(auditor_router)
from app.api.bulk_routes import router as bulk_router
app.include_router(bulk_router)
from app.api.asset_routes import router as asset_router
app.include_router(asset_router)
from app.api.funnel_routes import router as funnel_router
app.include_router(funnel_router)
app.include_router(contribution_router)
app.include_router(contribution_admin_router)


@app.exception_handler(HTTPException)
async def http_error_handler(_: Request, exc: HTTPException) -> JSONResponse:
    detail = exc.detail
    if isinstance(detail, dict) and {"code", "message"} <= detail.keys():
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": detail},
            headers=exc.headers,
        )
    return JSONResponse(
        status_code=exc.status_code,
        content={"error": {"code": "http_error", "message": str(detail)}},
        headers=exc.headers,
    )


@app.exception_handler(RequestValidationError)
async def validation_error_handler(
    _: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={
            "error": {
                "code": "request_validation_error",
                "message": "The request body is invalid",
                "details": jsonable_encoder(exc.errors()),
            }
        },
    )


@app.exception_handler(SQLAlchemyError)
async def database_error_handler(_: Request, exc: SQLAlchemyError) -> JSONResponse:
    logger.exception("Database operation failed", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "database_error",
                "message": "A database operation failed",
            }
        },
    )


@app.exception_handler(Exception)
async def unexpected_error_handler(_: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unexpected server error", exc_info=exc)
    return JSONResponse(
        status_code=500,
        content={
            "error": {
                "code": "internal_server_error",
                "message": "An unexpected error occurred",
            }
        },
    )
