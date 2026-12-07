"""pytest 配置：FastAPI TestClient + 内存版“版本化对象存储”。

假存储实现与 ``app.storage.ObjectStore`` 相同的方法面，支持：
- 按 (key, version_id) 保存不可变版本字节；
- ``corrupt_version`` 模拟归档位腐烂/篡改（登记摘要不变）；
- ``fail_read`` 模拟取档失败；
- ``hook`` 在某次 open_version 时触发（用于 TOCTOU 竞态测试）。
"""
from __future__ import annotations

import hashlib
import uuid
from pathlib import Path
from typing import Any, Callable

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Repository
from app.main import create_app
from app.storage import ArchiveStream, StoredMeta


class FakeStore:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}
        self.meta: dict[tuple[str, str], StoredMeta] = {}
        self.fail_read: set[tuple[str, str]] = set()
        self.corrupt: dict[tuple[str, str], bytes] = {}
        self.hook: Callable[[str, str], None] | None = None
        self.ensure_called = False

    # 与 ObjectStore 对齐的接口
    def ensure_bucket(self) -> None:
        self.ensure_called = True

    def ping(self) -> bool:
        return True

    def put_version(self, key, reader, length, content_type):
        chunks: list[bytes] = []
        while True:
            chunk = reader.read(65536)
            if not chunk:
                break
            chunks.append(chunk)
        data = b"".join(chunks)
        version_id = f"fake-ver-{uuid.uuid4().hex[:16]}"
        self.objects[(key, version_id)] = data
        self.meta[(key, version_id)] = StoredMeta(
            version_id=version_id,
            size=len(data),
            content_type=content_type,
            etag=hashlib.md5(data).hexdigest(),
        )
        return version_id

    def stat_version(self, key: str, version_id: str) -> StoredMeta:
        if (key, version_id) not in self.objects:
            from app.storage import ArchiveReadError

            raise ArchiveReadError(f"NoSuchVersion {key}@{version_id}")
        return self.meta[(key, version_id)]

    def open_version(self, key: str, version_id: str, offset: int = 0, length: int | None = None):
        from app.storage import ArchiveReadError

        if self.hook is not None:
            self.hook(key, version_id)
        if (key, version_id) in self.fail_read:
            raise ArchiveReadError(f"injected archive read failure for {key}@{version_id}")
        if (key, version_id) not in self.objects:
            raise ArchiveReadError(f"NoSuchVersion {key}@{version_id}")
        data = self.corrupt.get((key, version_id), self.objects[(key, version_id)])
        if offset or length is not None:
            end = len(data) if length is None else offset + length
            data = data[offset:end]

        def _gen():
            for i in range(0, len(data), 65536):
                yield data[i : i + 65536]

        return ArchiveStream(_gen())

    # 测试辅助
    def corrupt_version(self, key: str, version_id: str, payload: bytes) -> None:
        self.corrupt[(key, version_id)] = payload

    def inject_read_failure(self, key: str, version_id: str) -> None:
        self.fail_read.add((key, version_id))


@pytest.fixture()
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "state.db"


@pytest.fixture()
def repo(db_path: Path) -> Repository:
    r = Repository(str(db_path))
    r.init_schema()
    return r


@pytest.fixture()
def store() -> FakeStore:
    return FakeStore()


@pytest.fixture()
def app(repo: Repository, store: FakeStore):
    settings = Settings(database_path=repo.db_path)
    application = create_app(settings=settings, repo=repo, store=store)  # type: ignore[arg-type]
    return application


@pytest.fixture()
def client(app) -> Any:
    with TestClient(app) as c:
        yield c


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def upload_bytes(
    client: TestClient,
    key: str,
    data: bytes,
    *,
    filename: str = "clip.mp4",
    publish: bool = True,
    title: str | None = None,
    operator: str = "tester",
) -> Any:
    fields = {"publish": "true" if publish else "false", "operator": operator}
    if title is not None:
        fields["title"] = title
    return client.post(
        f"/api/v1/keys/{key}/uploads",
        files={"file": (filename, data, "video/mp4")},
        data=fields,
    )
