"""MinIO（S3 兼容、桶版本控制）访问封装。

- 上传始终写到具体键，MinIO 在版本控制桶中为每次写入分配 version_id；
- 恢复/点播都用 ``version_id`` 精确读取历史版本，绝不“读最新”；
- 读取层统一返回 :class:`ArchiveStream`，测试可用内存假实现替换。
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import BinaryIO, Callable, Iterator

from minio import Minio
from minio.commonconfig import ENABLED
from minio.error import S3Error
from minio.versioningconfig import VersioningConfig

from .config import Settings


class ArchiveError(Exception):
    """存储层不可用（桶初始化、上传等）。"""


class ArchiveReadError(Exception):
    """读取指定版本失败（版本不存在、网络中断、存储错误等）。"""


@dataclass(frozen=True)
class StoredMeta:
    version_id: str
    size: int
    content_type: str | None
    etag: str | None


class HashingReader:
    """包装上传文件流：MinIO 读取多少字节，就同步累计多少 SHA-256。"""

    def __init__(self, fp: BinaryIO) -> None:
        self.fp = fp
        self.hasher = hashlib.sha256()
        self.bytes_read = 0

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunk = self.fp.read()
        else:
            chunk = self.fp.read(size)
        if chunk:
            self.hasher.update(chunk)
            self.bytes_read += len(chunk)
        return chunk or b""

    @property
    def sha256(self) -> str:
        return self.hasher.hexdigest()


class ArchiveStream:
    """分块字节流 + 显式释放钩子，供校验与点播代理复用。"""

    def __init__(self, chunk_iter: Iterator[bytes], close: Callable[[], None] | None = None) -> None:
        self._chunk_iter = chunk_iter
        self._close_cb = close or (lambda: None)

    def iter_chunks(self, chunk_size: int = 256 * 1024) -> Iterator[bytes]:
        return self._chunk_iter

    def close(self) -> None:
        self._close_cb()


def hash_archive_stream(stream: ArchiveStream) -> tuple[str, int]:
    """完整消费归档流并计算 SHA-256 与总字节数；无论成败都关闭流。"""
    hasher = hashlib.sha256()
    total = 0
    try:
        for chunk in stream.iter_chunks():
            hasher.update(chunk)
            total += len(chunk)
        return hasher.hexdigest(), total
    finally:
        stream.close()


def _map_s3_read_error(exc: Exception, key: str, version_id: str) -> ArchiveReadError:
    if isinstance(exc, S3Error):
        return ArchiveReadError(
            f"S3 {exc.code} for {key}@{version_id}: {exc.message}"
        )
    return ArchiveReadError(f"{type(exc).__name__}: {exc}")


class ObjectStore:
    """真实 MinIO 实现。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.bucket = settings.minio_bucket
        self.client = Minio(
            endpoint=settings.minio_endpoint,
            access_key=settings.minio_access_key,
            secret_key=settings.minio_secret_key,
            secure=settings.minio_secure,
        )

    # ------------------------------------------------------------ lifecycle
    def ensure_bucket(self) -> None:
        """确保桶存在且已开启版本控制；启动时带重试。"""
        attempts = max(1, self.settings.storage_ready_attempts)
        interval = self.settings.storage_ready_interval
        last: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                if not self.client.bucket_exists(self.bucket):
                    self.client.make_bucket(self.bucket)
                self.client.set_bucket_versioning(
                    self.bucket, VersioningConfig(status=ENABLED)
                )
                return
            except Exception as exc:  # noqa: BLE001 - 启动期重试一切连接/配置错误
                last = exc
                if attempt == attempts:
                    break
                time.sleep(interval)
        raise ArchiveError(
            f"MinIO 桶 {self.bucket} 在 {attempts} 次尝试后仍不可用：{last}"
        )

    def ping(self) -> bool:
        try:
            return bool(self.client.bucket_exists(self.bucket))
        except Exception:
            return False

    # --------------------------------------------------------------- writes
    def put_version(
        self,
        key: str,
        reader: HashingReader | BinaryIO,
        length: int,
        content_type: str | None,
    ) -> str:
        try:
            result = self.client.put_object(
                self.bucket,
                key,
                data=reader,
                length=length,
                content_type=content_type or "application/octet-stream",
            )
        except S3Error as exc:
            raise ArchiveError(f"上传 {key} 失败：S3 {exc.code}: {exc.message}") from exc
        except Exception as exc:  # noqa: BLE001
            raise ArchiveError(f"上传 {key} 失败：{type(exc).__name__}: {exc}") from exc
        if not result.version_id:
            raise ArchiveError(f"MinIO 未返回版本 ID：key={key}")
        return result.version_id

    # ---------------------------------------------------------------- reads
    def stat_version(self, key: str, version_id: str) -> StoredMeta:
        try:
            obj = self.client.stat_object(self.bucket, key, version_id=version_id)
        except S3Error as exc:
            raise _map_s3_read_error(exc, key, version_id) from exc
        except Exception as exc:  # noqa: BLE001
            raise _map_s3_read_error(exc, key, version_id) from exc
        return StoredMeta(
            version_id=version_id,
            size=int(obj.size or 0),
            content_type=obj.content_type,
            etag=obj.etag,
        )

    def open_version(
        self,
        key: str,
        version_id: str,
        offset: int = 0,
        length: int | None = None,
    ) -> ArchiveStream:
        """打开指定版本的读取流；offset/length 用于 HTTP Range。"""
        kwargs: dict[str, object] = {"version_id": version_id}
        if offset:
            kwargs["offset"] = offset
        if length is not None:
            kwargs["length"] = length
        try:
            resp = self.client.get_object(self.bucket, key, **kwargs)  # type: ignore[arg-type]
        except S3Error as exc:
            raise _map_s3_read_error(exc, key, version_id) from exc
        except Exception as exc:  # noqa: BLE001
            raise _map_s3_read_error(exc, key, version_id) from exc

        def _chunks() -> Iterator[bytes]:
            try:
                for chunk in resp.stream(256 * 1024):
                    if chunk:
                        yield chunk
            except Exception as exc:  # noqa: BLE001 - 流中断交给上层判定
                raise ArchiveReadError(f"读取 {key}@{version_id} 流中断：{exc}") from exc

        def _close() -> None:
            for close_name in ("close", "release_conn"):
                fn = getattr(resp, close_name, None)
                if callable(fn):
                    try:
                        fn()
                    except Exception:  # noqa: BLE001
                        pass

        return ArchiveStream(_chunks(), close=_close)

    def read_and_hash(self, key: str, version_id: str) -> tuple[str, int]:
        """完整实读目标版本并计算 SHA-256 与字节数。"""
        return hash_archive_stream(self.open_version(key, version_id))
