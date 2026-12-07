"""请求/响应模型。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class TakedownRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=500, description="下架原因")
    operator: str | None = Field(default=None, max_length=128, description="操作人/库管")


class RecoverRequest(BaseModel):
    receipt_id: str = Field(..., min_length=1, max_length=128, description="本次下架回执 ID")
    target_version_id: str = Field(..., min_length=1, max_length=256, description="要恢复的历史版本 ID（MinIO version_id）")
    operator: str | None = Field(default=None, max_length=128)


class PublishRequest(BaseModel):
    version_id: str = Field(..., min_length=1, max_length=256)
    operator: str | None = Field(default=None, max_length=128)


class VersionOut(BaseModel):
    version_id: str
    sha256: str
    size: int
    content_type: str | None = None
    filename: str | None = None
    created_at: str


class ReceiptOut(BaseModel):
    receipt_id: str
    key: str
    takedown_version_id: str
    takedown_sha256: str
    reason: str | None = None
    operator: str | None = None
    created_at: str


class KeyStateOut(BaseModel):
    key: str
    title: str | None = None
    status: str
    current_version_id: str | None = None
    published_by: str | None = None
    source_receipt_id: str | None = None
    active_receipt_id: str | None = None
    created_at: str
    updated_at: str
    current_sha256: str | None = None
    current_size: int | None = None
    current_filename: str | None = None
    current_created_at: str | None = None
    versions: list[VersionOut] = []
    receipts: list[ReceiptOut] = []
    vod_url: str


class UploadResult(BaseModel):
    key: str
    title: str | None = None
    status: str
    published: bool
    version: VersionOut
    key_state: KeyStateOut


class TakedownResult(BaseModel):
    key: str
    receipt: ReceiptOut
    key_state: KeyStateOut
    vod_url: str


class RecoverResult(BaseModel):
    key: str
    receipt_id: str
    target_version_id: str
    sha256: str
    size: int
    verified: bool = True
    idempotent: bool = False
    status: str
    current_version_id: str
    restored_at: str
    vod_url: str


class RecoveryRecordOut(BaseModel):
    id: int
    receipt_id: str | None = None
    key: str
    target_version_id: str
    result: str
    detail: dict[str, Any] | None = None
    operator: str | None = None
    created_at: str
