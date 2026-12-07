"""对已启动栈（Docker Compose 或本地 uvicorn + MinIO/moto）的端到端测试。

仅当环境变量 BASE_URL 指向运行中的 API 时启用；
Docker 自测脚本会以 ``BASE_URL=http://api:8000`` 在容器内运行本文件。
所有键使用随机唯一名，不破坏播种的样例键。
"""
from __future__ import annotations

import hashlib
import os
import time
import uuid

import httpx
import pytest

BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
pytestmark = pytest.mark.skipif(not BASE_URL, reason="未设置 BASE_URL，跳过 live 集成测试")


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@pytest.fixture(scope="module")
def api():
    with httpx.Client(base_url=BASE_URL, timeout=60.0) as client:
        deadline = time.time() + 120
        while time.time() < deadline:
            try:
                r = client.get("/healthz")
                if r.status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        else:
            pytest.fail(f"API {BASE_URL} 长时间不可用")
        yield client


def upload(api: httpx.Client, key: str, data: bytes, filename: str = "clip.mp4", **data_fields):
    return api.post(
        f"/api/v1/keys/{key}/uploads",
        files={"file": (filename, data, "video/mp4")},
        data={"publish": "true", "operator": "live-test", **data_fields},
    )


def test_health_and_ready(api: httpx.Client):
    assert api.get("/healthz").json()["status"] == "ok"
    ready = api.get("/readyz")
    assert ready.status_code == 200, ready.text
    assert ready.json()["checks"]["minio_bucket"] == "ok"


def test_live_full_recovery_and_conflict(api: httpx.Client):
    suffix = uuid.uuid4().hex[:10]
    happy_key = f"videos/live-happy-{suffix}.mp4"
    race_key = f"videos/live-race-{suffix}.mp4"

    d1 = b"live-original-" + os.urandom(300_000)
    d2 = b"live-cut-" + os.urandom(120_000)
    d_new = b"live-same-name-new-" + os.urandom(200_000)

    # ---- 快乐路径：两版 → 下架 → 恢复指定 v1 → 实拉核对
    r = upload(api, happy_key, d1, filename="orig.mp4")
    assert r.status_code == 201, r.text
    v1 = r.json()["version"]["version_id"]
    assert r.json()["version"]["sha256"] == sha(d1)

    r = upload(api, happy_key, d2, filename="cut.mp4")
    assert r.status_code == 201, r.text
    v2 = r.json()["version"]["version_id"]

    r = api.post(f"/api/v1/keys/{happy_key}/takedown", json={"reason": "live 误下架", "operator": "t"})
    assert r.status_code == 200, r.text
    receipt = r.json()["receipt"]
    rid = receipt["receipt_id"]
    assert receipt["takedown_version_id"] == v2

    assert api.get(f"/api/v1/vod/{happy_key}").status_code == 410

    r = api.post(
        f"/api/v1/keys/{happy_key}/recover",
        json={"receipt_id": rid, "target_version_id": v1, "operator": "librarian"},
    )
    assert r.status_code == 200, r.text
    rec = r.json()
    assert rec["verified"] is True and rec["sha256"] == sha(d1)
    assert rec["current_version_id"] == v1

    vod = api.get(f"/api/v1/vod/{happy_key}")
    assert vod.status_code == 200
    assert vod.content == d1
    assert vod.headers["X-Version-Id"] == v1

    # Range 也对真实 MinIO 生效
    rr = api.get(f"/api/v1/vod/{happy_key}", headers={"Range": "bytes=1000-1999"})
    assert rr.status_code == 206
    assert rr.content == d1[1000:2000]

    # ---- 冲突路径：下架后同名新录像抢先发布，旧回执两次恢复均 409
    upload(api, race_key, d1)
    r = api.post(f"/api/v1/keys/{race_key}/takedown", json={"reason": "race setup"})
    rid2 = r.json()["receipt"]["receipt_id"]
    v_old = api.get(f"/api/v1/keys/{race_key}").json()["versions"][0]["version_id"]

    r = upload(api, race_key, d_new, filename="same-name.mp4")
    assert r.status_code == 201
    v_new = r.json()["version"]["version_id"]

    for _ in range(2):
        r = api.post(
            f"/api/v1/keys/{race_key}/recover",
            json={"receipt_id": rid2, "target_version_id": v_old},
        )
        assert r.status_code == 409
        assert r.json()["error"]["code"] == "CONFLICT_NEW_PUBLISHED"

    vod = api.get(f"/api/v1/vod/{race_key}")
    assert vod.status_code == 200 and vod.content == d_new
    assert vod.headers["X-Version-Id"] == v_new

    # 审计记录可查
    records = api.get(f"/api/v1/recovery-records?key={race_key}").json()
    assert any(x["result"] == "CONFLICT" for x in records)
    audits = api.get(f"/api/v1/audit?key={happy_key}").json()
    actions = {a["action"] for a in audits}
    assert {"UPLOAD", "TAKEDOWN", "RECOVER"} <= actions


def test_live_seeded_sample_is_taken_down(api: httpx.Client):
    """Compose 播种的样例键应当存在且处于下架状态，回执与目标版本可解析。"""
    key = os.environ.get("SEED_KEY", "videos/robotics-lecture.mp4")
    r = api.get(f"/api/v1/keys/{key}")
    if r.status_code == 404:
        pytest.skip("种子样例键不存在（可能是本地非 Compose 栈）")
    assert r.status_code == 200, r.text
    detail = r.json()
    assert detail["status"] == "OFFLINE"
    assert detail["active_receipt_id"]
    assert len(detail["versions"]) >= 2
    assert detail["receipts"], "应至少有一张下架回执"
    vod = api.get(f"/api/v1/vod/{key}")
    assert vod.status_code == 410
