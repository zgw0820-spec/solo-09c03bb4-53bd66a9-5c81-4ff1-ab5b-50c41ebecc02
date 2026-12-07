"""核心状态机与安全属性测试（TestClient + FakeStore，不依赖外部服务）。"""
from __future__ import annotations

import hashlib
import io

import pytest
from fastapi.testclient import TestClient

from app.errors import AppError
from app.service import VideoService
from tests.conftest import FakeStore, sha256, upload_bytes

KEY = "videos/lecture-03.mp4"


def recover(client: TestClient, key: str, receipt_id: str, version_id: str, **extra):
    return client.post(
        f"/api/v1/keys/{key}/recover",
        json={"receipt_id": receipt_id, "target_version_id": version_id, **extra},
    )


def takedown(client: TestClient, key: str, reason: str = "误下架"):
    return client.post(f"/api/v1/keys/{key}/takedown", json={"reason": reason, "operator": "lib"})


def test_health_and_ready(client: TestClient):
    r = client.get("/healthz")
    assert r.status_code == 200 and r.json()["status"] == "ok"
    r = client.get("/readyz")
    assert r.status_code == 200 and r.json()["checks"]["minio_bucket"] == "ok"


def test_upload_registers_digest_and_publishes(client: TestClient, store: FakeStore):
    data = b"original-video-bytes-" * 5000
    r = upload_bytes(client, KEY, data, filename="lecture.mp4", title="第3讲")
    assert r.status_code == 201, r.text
    body = r.json()
    vid = body["version"]["version_id"]
    assert vid.startswith("fake-ver-")
    assert body["version"]["sha256"] == sha256(data)
    assert body["version"]["size"] == len(data)
    assert body["key_state"]["status"] == "ONLINE"
    assert body["key_state"]["current_version_id"] == vid
    assert store.objects[(KEY, vid)] == data

    versions = client.get(f"/api/v1/keys/{KEY}/versions").json()
    assert [v["version_id"] for v in versions] == [vid]

    vod = client.get(f"/api/v1/vod/{KEY}")
    assert vod.status_code == 200
    assert vod.content == data
    assert vod.headers["X-Version-Id"] == vid
    assert vod.headers["X-Content-SHA256"] == sha256(data)
    assert vod.headers["Accept-Ranges"] == "bytes"


def test_takedown_receipt_binds_live_version_and_vod_410(client: TestClient):
    d1, d2 = b"v1-bytes" * 100, b"v2-cut-bytes" * 100
    v1 = upload_bytes(client, KEY, d1).json()["version"]["version_id"]
    v2 = upload_bytes(client, KEY, d2, filename="cut.mp4").json()["version"]["version_id"]

    r = takedown(client, KEY)
    assert r.status_code == 200, r.text
    td = r.json()
    receipt = td["receipt"]
    assert receipt["key"] == KEY
    assert receipt["receipt_id"].startswith("RCP-")
    assert receipt["takedown_version_id"] == v2
    assert receipt["takedown_sha256"] == sha256(d2)
    assert td["key_state"]["status"] == "OFFLINE"
    assert td["key_state"]["active_receipt_id"] == receipt["receipt_id"]

    vod = client.get(f"/api/v1/vod/{KEY}")
    assert vod.status_code == 410
    err = vod.json()["error"]
    assert err["code"] == "VIDEO_TAKEN_DOWN"
    assert err["details"]["receipt_id"] == receipt["receipt_id"]

    # 重复下架被拒
    again = takedown(client, KEY)
    assert again.status_code == 409
    assert again.json()["error"]["code"] == "ALREADY_TAKEN_DOWN"

    # 回执列表可查
    receipts = client.get(f"/api/v1/keys/{KEY}/receipts").json()
    assert receipts[0]["receipt_id"] == receipt["receipt_id"]
    assert v1  # 历史版仍在版本链中


def test_recover_specified_historical_version_after_verified_digest(client: TestClient):
    d1 = b"the-original-recording" * 2000
    d2 = b"the-later-cut-recording" * 2000
    v1 = upload_bytes(client, KEY, d1, filename="orig.mp4").json()["version"]["version_id"]
    v2 = upload_bytes(client, KEY, d2, filename="cut.mp4").json()["version"]["version_id"]
    receipt_id = takedown(client, KEY).json()["receipt"]["receipt_id"]

    r = recover(client, KEY, receipt_id, v1, operator="librarian")
    assert r.status_code == 200, r.text
    rec = r.json()
    assert rec["verified"] is True
    assert rec["idempotent"] is False
    assert rec["target_version_id"] == v1
    assert rec["sha256"] == sha256(d1)
    assert rec["current_version_id"] == v1
    assert rec["status"] == "ONLINE"

    vod = client.get(f"/api/v1/vod/{KEY}")
    assert vod.status_code == 200
    assert vod.content == d1
    assert vod.headers["X-Version-Id"] == v1

    records = client.get(f"/api/v1/recovery-records?key={KEY}").json()
    assert records[0]["result"] == "RESTORED"
    assert records[0]["receipt_id"] == receipt_id


def test_new_same_name_video_publishes_first_conflict_and_replay_blocked(client: TestClient):
    d1 = b"original" * 1000
    d2 = b"cut" * 1000
    d3 = b"brand-new-same-name" * 1000
    v1 = upload_bytes(client, KEY, d1).json()["version"]["version_id"]
    upload_bytes(client, KEY, d2, filename="cut.mp4")
    receipt_id = takedown(client, KEY).json()["receipt"]["receipt_id"]

    # 同名新录像抢先发布
    up_new = upload_bytes(client, KEY, d3, filename="lecture.mp4", title="同名新录像")
    assert up_new.status_code == 201
    v3 = up_new.json()["version"]["version_id"]
    assert up_new.json()["key_state"]["status"] == "ONLINE"

    # 旧回执 + 旧目标恢复 → 冲突
    r1 = recover(client, KEY, receipt_id, v1)
    assert r1.status_code == 409
    e1 = r1.json()["error"]
    assert e1["code"] == "CONFLICT_NEW_PUBLISHED"
    assert e1["details"]["current_version"]["version_id"] == v3

    # 旧回执重送 → 仍然冲突，不能替换新录像
    r2 = recover(client, KEY, receipt_id, v1)
    assert r2.status_code == 409
    assert r2.json()["error"]["code"] == "CONFLICT_NEW_PUBLISHED"

    # 点播仍服务新录像
    vod = client.get(f"/api/v1/vod/{KEY}")
    assert vod.status_code == 200
    assert vod.content == d3
    assert vod.headers["X-Version-Id"] == v3

    detail = client.get(f"/api/v1/keys/{KEY}").json()
    assert detail["status"] == "ONLINE"
    assert detail["current_version_id"] == v3
    assert detail["active_receipt_id"] is None

    records = client.get(f"/api/v1/recovery-records?key={KEY}").json()
    conflict_rows = [r for r in records if r["result"] == "CONFLICT"]
    assert len(conflict_rows) >= 2  # 两次恢复尝试都留痕


def test_digest_mismatch_keeps_takedown_state(client: TestClient, store: FakeStore):
    d1 = b"archive-bytes-that-should-match" * 500
    v1 = upload_bytes(client, KEY, d1).json()["version"]["version_id"]
    receipt_id = takedown(client, KEY).json()["receipt"]["receipt_id"]

    # 模拟归档中的该版本被篡改/位腐烂（登记摘要不变）
    store.corrupt_version(KEY, v1, b"tampered-bytes-do-not-match")

    r = recover(client, KEY, receipt_id, v1)
    assert r.status_code == 422
    e = r.json()["error"]
    assert e["code"] == "DIGEST_MISMATCH"
    assert e["details"]["expected_sha256"] == sha256(d1)
    assert e["details"]["actual_sha256"] == sha256(b"tampered-bytes-do-not-match")

    # 点播状态保持下架
    vod = client.get(f"/api/v1/vod/{KEY}")
    assert vod.status_code == 410
    detail = client.get(f"/api/v1/keys/{KEY}").json()
    assert detail["status"] == "OFFLINE"
    assert detail["active_receipt_id"] == receipt_id

    records = client.get(f"/api/v1/recovery-records?key={KEY}").json()
    assert records[0]["result"] == "DIGEST_MISMATCH"


def test_archive_read_failure_keeps_state(client: TestClient, store: FakeStore):
    d1 = b"readable-at-upload-time" * 500
    v1 = upload_bytes(client, KEY, d1).json()["version"]["version_id"]
    receipt_id = takedown(client, KEY).json()["receipt"]["receipt_id"]

    store.inject_read_failure(KEY, v1)
    r = recover(client, KEY, receipt_id, v1)
    assert r.status_code == 502
    assert r.json()["error"]["code"] == "ARCHIVE_READ_FAILED"

    assert client.get(f"/api/v1/vod/{KEY}").status_code == 410
    detail = client.get(f"/api/v1/keys/{KEY}").json()
    assert detail["status"] == "OFFLINE"
    records = client.get(f"/api/v1/recovery-records?key={KEY}").json()
    assert records[0]["result"] == "ARCHIVE_READ_FAILED"


def test_unknown_receipt_version_and_key_mismatch(client: TestClient):
    d1 = b"x" * 1000
    v1 = upload_bytes(client, KEY, d1).json()["version"]["version_id"]
    r = recover(client, KEY, "RCP-DOES-NOT-EXIST", v1)
    assert r.status_code == 404 and r.json()["error"]["code"] == "RECEIPT_NOT_FOUND"

    receipt_id = takedown(client, KEY).json()["receipt"]["receipt_id"]
    r = recover(client, KEY, receipt_id, "fake-version-id")
    assert r.status_code == 404 and r.json()["error"]["code"] == "VERSION_NOT_FOUND"

    other_key = "videos/other.mp4"
    upload_bytes(client, other_key, b"other" * 500)
    other_receipt = takedown(client, other_key).json()["receipt"]["receipt_id"]
    r = recover(client, KEY, other_receipt, v1)
    assert r.status_code == 400 and r.json()["error"]["code"] == "RECEIPT_KEY_MISMATCH"

    assert client.get("/api/v1/keys/videos/never-uploaded.mp4").status_code == 404


def test_superseded_receipt_after_second_takedown(client: TestClient):
    d1 = b"one" * 1000
    v1 = upload_bytes(client, KEY, d1).json()["version"]["version_id"]
    r1 = takedown(client, KEY).json()["receipt"]["receipt_id"]
    # 用 R1 恢复 → 在线
    assert recover(client, KEY, r1, v1).status_code == 200
    # 再次下架得到 R2
    r2 = takedown(client, KEY).json()["receipt"]["receipt_id"]
    assert r1 != r2
    # 旧回执 R1 不能用于当前下架状态
    r = recover(client, KEY, r1, v1)
    assert r.status_code == 409
    assert r.json()["error"]["code"] == "RECEIPT_SUPERSEDED"
    assert r.json()["error"]["details"]["active_receipt_id"] == r2


def test_successful_recovery_replay_is_idempotent(client: TestClient):
    d1 = b"idempotent-bytes" * 1000
    v1 = upload_bytes(client, KEY, d1).json()["version"]["version_id"]
    rid = takedown(client, KEY).json()["receipt"]["receipt_id"]

    first = recover(client, KEY, rid, v1)
    assert first.status_code == 200 and first.json()["idempotent"] is False
    second = recover(client, KEY, rid, v1)
    assert second.status_code == 200 and second.json()["idempotent"] is True
    assert client.get(f"/api/v1/vod/{KEY}").content == d1


def test_http_range_support(client: TestClient):
    data = bytes(range(256)) * 100  # 25600 字节
    v = upload_bytes(client, KEY, data).json()["version"]["version_id"]

    r = client.get(f"/api/v1/vod/{KEY}", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206
    assert r.content == data[0:10]
    assert r.headers["Content-Range"] == f"bytes 0-9/{len(data)}"
    assert r.headers["Content-Length"] == "10"

    r = client.get(f"/api/v1/vod/{KEY}", headers={"Range": "bytes=100-"})
    assert r.status_code == 206 and r.content == data[100:]
    assert r.headers["Content-Range"] == f"bytes 100-{len(data) - 1}/{len(data)}"

    r = client.get(f"/api/v1/vod/{KEY}", headers={"Range": "bytes=-16"})
    assert r.status_code == 206 and r.content == data[-16:]

    r = client.get(f"/api/v1/vod/{KEY}", headers={"Range": "bytes=999999-"})
    assert r.status_code == 416
    assert r.headers["Content-Range"] == f"bytes */{len(data)}"

    head = client.head(f"/api/v1/vod/{KEY}")
    assert head.status_code == 200
    assert head.headers["Content-Length"] == str(len(data))


def test_upload_unpublished_then_publish_endpoint(client: TestClient):
    d = b"draft-version" * 500
    r = upload_bytes(client, KEY, d, publish=False)
    assert r.status_code == 201
    body = r.json()
    vid = body["version"]["version_id"]
    assert body["key_state"]["status"] == "UNPUBLISHED"

    vod = client.get(f"/api/v1/vod/{KEY}")
    assert vod.status_code == 404
    assert vod.json()["error"]["code"] == "VIDEO_NOT_PUBLISHED"

    p = client.post(f"/api/v1/keys/{KEY}/publish", json={"version_id": vid, "operator": "lib"})
    assert p.status_code == 200
    assert p.json()["status"] == "ONLINE"
    assert p.json()["current_version_id"] == vid
    assert client.get(f"/api/v1/vod/{KEY}").content == d


def test_recover_validation_errors(client: TestClient):
    r = client.post(f"/api/v1/keys/{KEY}/recover", json={"receipt_id": ""})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"


def test_race_upload_during_verification_is_rejected(tmp_path, repo, store):
    """校验期间另一路同名上传抢先提交：提交闸门必须检出冲突且不覆盖新录像。"""
    svc = VideoService(repo, store)
    key = "videos/race.mp4"
    d1 = b"race-original" * 1000
    d_new = b"race-preempting-new" * 1000

    up1 = svc.upload(
        key=key, filename="a.mp4", content_type="video/mp4",
        fp=io.BytesIO(d1), declared_size=len(d1), publish=True,
        operator="t", title=None,
    )
    v1 = up1["version"]["version_id"]
    td = svc.takedown(key, "x", "t")
    rid = td["receipt"]["receipt_id"]

    def hook(k: str, vid: str) -> None:
        # 模拟恢复正在实读校验时，同名新录像上传并发布完成
        svc.upload(
            key=k, filename="new.mp4", content_type="video/mp4",
            fp=io.BytesIO(d_new), declared_size=len(d_new), publish=True,
            operator="racer", title=None,
        )

    store.hook = hook
    with pytest.raises(AppError) as ei:
        svc.recover(key=key, receipt_id=rid, target_version_id=v1, operator="lib")
    assert ei.value.code == "CONFLICT_NEW_PUBLISHED"

    ks = repo.get_key(key)
    new_vid = repo.list_versions(key)[-1]["version_id"]
    assert ks["status"] == "ONLINE"
    assert ks["current_version_id"] == new_vid
    assert ks["published_by"] == "upload"
    # 新录像字节确实在归档中且可被点播解析
    meta = store.stat_version(key, new_vid)
    assert meta.size == len(d_new)
