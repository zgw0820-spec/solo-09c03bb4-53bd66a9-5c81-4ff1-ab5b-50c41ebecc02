"""小工具：UTC 时间、回执 ID、SHA-256 流式计算。"""
from __future__ import annotations

import hashlib
import secrets
from datetime import datetime, timezone
from typing import BinaryIO


def now_iso() -> str:
    """UTC ISO-8601，秒级精度 + Z 后缀。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")


def new_receipt_id() -> str:
    """RCP-20261207T093015Z-AB12CD 形式，可读且全局唯一。"""
    return f"RCP-{now_compact()}-{secrets.token_hex(3).upper()}"


def sha256_stream(fp: BinaryIO, chunk_size: int = 1024 * 1024) -> str:
    h = hashlib.sha256()
    while True:
        chunk = fp.read(chunk_size)
        if not chunk:
            break
        h.update(chunk)
    return h.hexdigest()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()
