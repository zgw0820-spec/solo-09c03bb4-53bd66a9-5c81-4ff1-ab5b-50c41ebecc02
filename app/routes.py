"""HTTP 路由：键/版本/回执查询、同名上传、下架、恢复、发布、点播代理。"""
from __future__ import annotations

import os
from typing import Any

from fastapi import APIRouter, File, Form, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse

from . import errors as err
from .schemas import (
    PublishRequest,
    RecoverRequest,
    RecoveryRecordOut,
    TakedownRequest,
    UploadResult,
    KeyStateOut,
    ReceiptOut,
    VersionOut,
)
from .service import VideoService
from .storage import ArchiveStream

router = APIRouter(prefix="/api/v1", tags=["video-recovery"])


def service(request: Request) -> VideoService:
    return request.app.state.service


# ------------------------------------------------------------------ queries
@router.get("/keys", response_model=list[KeyStateOut], summary="列出所有录像键及其状态")
def list_keys(request: Request) -> list[dict[str, Any]]:
    return service(request).list_key_details()


@router.get(
    "/keys/{key:path}/versions",
    response_model=list[VersionOut],
    summary="列出单键的全部历史版本（含上传时登记的 SHA-256）",
)
def list_versions(key: str, request: Request) -> list[dict[str, Any]]:
    return service(request).list_versions(key)


@router.get(
    "/keys/{key:path}/receipts",
    response_model=list[ReceiptOut],
    summary="列出单键的全部下架回执",
)
def list_receipts(key: str, request: Request) -> list[dict[str, Any]]:
    return service(request).list_receipts(key)


@router.get("/recovery-records", response_model=list[RecoveryRecordOut], summary="恢复尝试审计记录")
def list_recovery_records(request: Request, key: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    return request.app.state.repo.list_recovery_records(key=key, limit=limit)


@router.get("/audit", summary="关键动作审计事件")
def list_audit(request: Request, key: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
    return request.app.state.repo.list_audit(key=key, limit=limit)


# ------------------------------------------------------------------ writes
@router.post(
    "/keys/{key:path}/uploads",
    response_model=UploadResult,
    status_code=201,
    summary="同名上传：写入 MinIO 新版本、登记 SHA-256，默认立即发布到点播地址",
)
def upload(
    key: str,
    request: Request,
    file: UploadFile = File(..., description="录像文件"),
    title: str | None = Form(default=None),
    publish: bool = Form(default=True),
    operator: str | None = Form(default=None),
) -> dict[str, Any]:
    svc = service(request)
    fp = file.file
    try:
        fp.seek(0, os.SEEK_END)
        declared_size = fp.tell()
        fp.seek(0)
    except (OSError, AttributeError):
        declared_size = 0
    return svc.upload(
        key=key,
        filename=file.filename,
        content_type=file.content_type,
        fp=fp,
        declared_size=declared_size,
        publish=publish,
        operator=operator,
        title=title,
    )


@router.post(
    "/keys/{key:path}/takedown",
    response_model=dict,
    summary="下架：当前在线版本下线并生成带版本快照的回执",
)
def takedown(key: str, body: TakedownRequest, request: Request) -> dict[str, Any]:
    result = service(request).takedown(
        key=key, reason=body.reason, operator=body.operator
    )
    return result


@router.post(
    "/keys/{key:path}/recover",
    response_model=dict,
    summary="单键恢复：凭本次下架回执 + 目标版本 ID，实读校验 SHA-256 后恢复点播",
)
def recover(key: str, body: RecoverRequest, request: Request) -> dict[str, Any]:
    return service(request).recover(
        key=key,
        receipt_id=body.receipt_id,
        target_version_id=body.target_version_id,
        operator=body.operator,
    )


@router.post(
    "/keys/{key:path}/publish",
    response_model=KeyStateOut,
    summary="把某个已登记版本发布到点播地址（上传时 publish=false 后的补发布）",
)
def publish(key: str, body: PublishRequest, request: Request) -> dict[str, Any]:
    return service(request).publish(key=key, version_id=body.version_id, operator=body.operator)


# 注意：泛型详情路由必须放在所有 /keys/{key:path}/<sub> 路由之后注册。
@router.get("/keys/{key:path}", response_model=KeyStateOut, summary="查询单键状态、版本链与回执")
def get_key(key: str, request: Request) -> dict[str, Any]:
    return service(request).key_detail(key)


# --------------------------------------------------------------------- VOD
def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    """解析单段 ``bytes=start-end``；返回闭区间 [start, end]，非法/不可满足返回 None。"""
    if not header or not header.startswith("bytes="):
        return None
    spec = header[len("bytes="):].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if start_s == "":  # bytes=-suffix
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s != "" else size - 1
    except ValueError:
        return None
    if start < 0 or end < start or start >= size:
        return None
    end = min(end, size - 1)
    return start, end


def _body_iter(stream: ArchiveStream):
    try:
        for chunk in stream.iter_chunks():
            yield chunk
    finally:
        stream.close()


@router.api_route(
    "/vod/{key:path}",
    methods=["GET", "HEAD"],
    summary="原点播地址：始终代理当前发布版本（支持 Range 拖拽）",
)
def vod(key: str, request: Request) -> Response:
    svc = service(request)
    resolved = svc.vod_resolve(key)  # 下架/缺失在此抛 AppError
    ks = resolved["key_state"]
    version = resolved["version"]
    meta = resolved["meta"]
    store = request.app.state.store

    version_id = version["version_id"]
    size = int(meta.size or version["size"] or 0)
    content_type = meta.content_type or version.get("content_type") or "video/mp4"

    base_headers = {
        "Accept-Ranges": "bytes",
        "Content-Type": content_type,
        "X-Video-Key": key,
        "X-Version-Id": version_id,
        "X-Content-SHA256": version["sha256"],
        "Cache-Control": "no-cache",
    }

    if request.method == "HEAD":
        base_headers["Content-Length"] = str(size)
        return Response(status_code=200, headers=base_headers)

    range_header = request.headers.get("range")
    if range_header:
        span = _parse_range(range_header, size)
        if span is None:
            return Response(
                status_code=416,
                headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
            )
        start, end = span
        length = end - start + 1
        stream = store.open_version(key, version_id, offset=start, length=length)
        headers = dict(base_headers)
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        headers["Content-Length"] = str(length)
        return StreamingResponse(
            _body_iter(stream), status_code=206, headers=headers, media_type=content_type
        )

    stream = store.open_version(key, version_id)
    headers = dict(base_headers)
    headers["Content-Length"] = str(size)
    return StreamingResponse(
        _body_iter(stream), status_code=200, headers=headers, media_type=content_type
    )
