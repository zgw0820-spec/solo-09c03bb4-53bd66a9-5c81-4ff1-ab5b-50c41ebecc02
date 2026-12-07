"""FastAPI 应用工厂与入口。

运行：``uvicorn app.main:app --host 0.0.0.0 --port 8000``
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from . import __version__
from .config import Settings
from .db import Repository
from .errors import AppError
from .routes import router
from .service import VideoService
from .storage import ArchiveReadError, ObjectStore

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("video-recovery")


def create_app(
    settings: Settings | None = None,
    repo: Repository | None = None,
    store: ObjectStore | None = None,
) -> FastAPI:
    settings = settings or Settings()

    app = FastAPI(
        title="单键录像恢复 API",
        version=__version__,
        description=(
            "FastAPI + 开启版本控制的 MinIO：单键（同名录像）的点播代理、"
            "上传摘要登记、下架回执与带 SHA-256 校验的历史版本恢复。"
        ),
    )

    app.state.settings = settings
    app.state.repo = repo or Repository(settings.database_path)
    app.state.store = store or ObjectStore(settings)
    app.state.service = VideoService(app.state.repo, app.state.store)

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        logger.info("初始化 SQLite 元数据：%s", settings.database_path)
        app.state.repo.init_schema()
        logger.info("连接并确保 MinIO 桶开启版本控制：%s/%s",
                    settings.minio_endpoint, settings.minio_bucket)
        app.state.store.ensure_bucket()
        logger.info("服务就绪")
        yield

    app.router.lifespan_context = lifespan

    # ------------------------------------------------------- error handlers
    @app.exception_handler(AppError)
    async def app_error_handler(_request: Request, exc: AppError) -> JSONResponse:
        if exc.status_code >= 500:
            logger.error("业务错误 %s: %s details=%s", exc.code, exc.message, exc.details)
        else:
            logger.info("业务拒绝 %s: %s", exc.code, exc.message)
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload())

    @app.exception_handler(ArchiveReadError)
    async def archive_read_handler(_request: Request, exc: ArchiveReadError) -> JSONResponse:
        logger.error("归档读取失败：%s", exc)
        return JSONResponse(
            status_code=502,
            content={
                "error": {
                    "code": "ARCHIVE_READ_FAILED",
                    "message": "从版本化对象存储读取目标版本失败，点播状态保持不变",
                    "details": {"reason": str(exc)},
                }
            },
        )

    @app.exception_handler(RequestValidationError)
    async def validation_handler(_request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "VALIDATION_ERROR",
                    "message": "请求参数校验失败",
                    "details": {"errors": exc.errors()},
                }
            },
        )

    @app.exception_handler(Exception)
    async def unhandled_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("未处理异常 %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content={
                "error": {
                    "code": "INTERNAL_ERROR",
                    "message": f"服务内部错误：{type(exc).__name__}",
                    "details": {},
                }
            },
        )

    # ------------------------------------------------------------- health
    @app.get("/healthz", tags=["meta"], summary="存活探针")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "service": "video-recovery", "version": __version__}

    @app.get("/readyz", tags=["meta"], summary="就绪探针（DB + MinIO 桶）")
    def readyz() -> JSONResponse:
        checks: dict[str, Any] = {}
        ok = True
        try:
            app.state.repo.get_key("__ready_probe__")
            checks["sqlite"] = "ok"
        except Exception as exc:  # noqa: BLE001
            ok = False
            checks["sqlite"] = f"error: {type(exc).__name__}"
        try:
            checks["minio_bucket"] = "ok" if app.state.store.ping() else "unreachable"
            if checks["minio_bucket"] != "ok":
                ok = False
        except Exception as exc:  # noqa: BLE001
            ok = False
            checks["minio_bucket"] = f"error: {type(exc).__name__}"
        return JSONResponse(status_code=200 if ok else 503, content={"status": "ready" if ok else "not_ready", "checks": checks})

    @app.get("/", tags=["meta"], summary="服务信息")
    def root() -> dict[str, Any]:
        return {
            "service": "video-recovery",
            "version": __version__,
            "docs": "/docs",
            "health": "/healthz",
            "api_prefix": "/api/v1",
            "vod_example": f"/api/v1/vod/{settings.seed_key}",
            "flow": [
                "POST /api/v1/keys/{key}/uploads  (同名上传，登记 SHA-256 并发布)",
                "POST /api/v1/keys/{key}/takedown (下架，返回 receipt_id)",
                "POST /api/v1/keys/{key}/recover  (receipt_id + target_version_id，校验后恢复)",
                "GET  /api/v1/vod/{key}           (原点播地址代理当前版本)",
            ],
        }

    app.include_router(router)
    return app


app = create_app()
