"""种子数据：通过服务自身 API 构造“已下架的录像样例”。

场景（键 ``videos/robotics-lecture.mp4``）：
1. 上传原始版 robotics-lecture-original.mp4 → v1（希望恢复的指定历史版）；
2. 上传精剪版 robotics-lecture-cut.mp4 → v2（下架时的在线版本）；
3. 调用下架接口 → 得到本次下架回执 RCP-...，点播地址返回 410；
4. 把回执/版本 ID/摘要写入 demo/seed-state.json，供 scripts/demo.py 与人工演示使用。

幂等：若该键已处于“已下架且带活动回执”的种子状态，则只刷新状态文件。
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from urllib.parse import quote

import httpx

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "samples"
DEMO_DIR = ROOT / "demo"

SEED_KEY = os.environ.get("SEED_KEY", "videos/robotics-lecture.mp4")
BASE_URL = os.environ.get("SEED_API_BASE", "http://127.0.0.1:8000").rstrip("/")
PUBLIC_BASE = os.environ.get("PUBLIC_API_BASE", "http://localhost:8000").rstrip("/")
STATE_PATH = Path(os.environ.get("DEMO_STATE_PATH", str(DEMO_DIR / "seed-state.json")))

ORIGINAL = SAMPLES / "robotics-lecture-original.mp4"
CUT = SAMPLES / "robotics-lecture-cut.mp4"
NEW = SAMPLES / "robotics-lecture-new.mp4"

TITLE = "机器人导论 · 第3讲（误下架演示样例）"


def log(msg: str) -> None:
    print(f"[seed] {msg}", flush=True)


def wait_for_api(client: httpx.Client, timeout_s: int = 120) -> None:
    deadline = time.time() + timeout_s
    last_err: Exception | None = None
    while time.time() < deadline:
        try:
            r = client.get("/healthz", timeout=3)
            if r.status_code == 200:
                log(f"API 已就绪：{BASE_URL}")
                return
        except Exception as exc:  # noqa: BLE001
            last_err = exc
        time.sleep(1.0)
    raise RuntimeError(f"等待 API 就绪超时：{last_err}")


def upload_sample(
    client: httpx.Client, key: str, path: Path, title: str, *, publish: bool = True
) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"样例文件不存在：{path}（请先用 scripts/make-samples.sh 生成）")
    log(f"上传 {path.name} ({path.stat().st_size} bytes) → {key} publish={publish}")
    with path.open("rb") as fh:
        resp = client.post(
            f"/api/v1/keys/{quote(key, safe='/')}/uploads",
            files={"file": (path.name, fh, "video/mp4")},
            data={
                "title": title,
                "publish": "true" if publish else "false",
                "operator": "seed",
            },
            timeout=60,
        )
    if resp.status_code not in (200, 201):
        raise RuntimeError(f"上传失败 {resp.status_code}: {resp.text}")
    body = resp.json()
    log(
        f"  版本 ID={body['version']['version_id']} "
        f"sha256={body['version']['sha256'][:16]}…"
    )
    return body


def write_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp.replace(STATE_PATH)
    log(f"演示状态已写入 {STATE_PATH}")


def main() -> int:
    for p in (ORIGINAL, CUT, NEW):
        if not p.exists():
            log(f"缺少样例 {p}，尝试运行 scripts/make-samples.sh 生成")
            return 2

    with httpx.Client(base_url=BASE_URL) as client:
        wait_for_api(client)

        detail_resp = client.get(f"/api/v1/keys/{quote(SEED_KEY, safe='/')}", timeout=10)
        if detail_resp.status_code == 200:
            detail = detail_resp.json()
            if detail["status"] == "OFFLINE" and detail.get("active_receipt_id"):
                receipt_id = detail["active_receipt_id"]
                receipt = next(
                    (r for r in detail["receipts"] if r["receipt_id"] == receipt_id),
                    detail["receipts"][0] if detail["receipts"] else None,
                )
                versions = detail["versions"]
                target = versions[0]  # 最旧的原始版作为“指定历史版”
                state = {
                    "api_base": PUBLIC_BASE,
                    "seed_api_base": BASE_URL,
                    "key": SEED_KEY,
                    "title": detail.get("title") or TITLE,
                    "seed_receipt_id": receipt_id,
                    "takedown_version_id": receipt["takedown_version_id"] if receipt else None,
                    "target_version_id": target["version_id"],
                    "target_sha256": target["sha256"],
                    "samples": {
                        "original": str(ORIGINAL.relative_to(ROOT)),
                        "cut": str(CUT.relative_to(ROOT)),
                        "new": str(NEW.relative_to(ROOT)),
                    },
                    "vod_url": f"{PUBLIC_BASE}/api/v1/vod/{SEED_KEY}",
                    "seeded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                    "note": "种子样例已存在且处于下架状态，未重复构造",
                }
                write_state(state)
                log("种子样例已存在（OFFLINE），复用既有回执。")
                print_banner(state)
                return 0
            log(f"种子键已存在但状态为 {detail['status']}，演示可能已被执行过；"
                "请运行 scripts/reset-demo.sh 重置后重新播种。")
            return 3

        # 1) 原始历史版 v1
        v1 = upload_sample(client, SEED_KEY, ORIGINAL, TITLE)
        target_version_id = v1["version"]["version_id"]
        target_sha = v1["version"]["sha256"]

        # 2) 精剪版 v2（随后下架时的在线版本）
        v2 = upload_sample(client, SEED_KEY, CUT, TITLE)
        cut_version_id = v2["version"]["version_id"]

        # 3) 下架，取得本次回执
        log("调用下架接口生成回执 …")
        td = client.post(
            f"/api/v1/keys/{quote(SEED_KEY, safe='/')}/takedown",
            json={"reason": "误操作下架（平台归档演示数据）", "operator": "seed"},
            timeout=10,
        )
        if td.status_code != 200:
            raise RuntimeError(f"下架失败 {td.status_code}: {td.text}")
        td_body = td.json()
        receipt = td_body["receipt"]
        receipt_id = receipt["receipt_id"]

        state = {
            "api_base": PUBLIC_BASE,
            "seed_api_base": BASE_URL,
            "key": SEED_KEY,
            "title": TITLE,
            "seed_receipt_id": receipt_id,
            "takedown_version_id": receipt["takedown_version_id"],
            "takedown_sha256": receipt["takedown_sha256"],
            "target_version_id": target_version_id,
            "target_sha256": target_sha,
            "cut_version_id": cut_version_id,
            "samples": {
                "original": str(ORIGINAL.relative_to(ROOT)),
                "cut": str(CUT.relative_to(ROOT)),
                "new": str(NEW.relative_to(ROOT)),
            },
            "vod_url": f"{PUBLIC_BASE}/api/v1/vod/{SEED_KEY}",
            "seeded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "note": "已下架样例：回执绑定精剪版；恢复目标为原始历史版 v1",
        }
        write_state(state)
        print_banner(state)
    return 0


def print_banner(state: dict) -> None:
    print()
    print("=" * 72)
    print(" 已下架的录像样例已就绪")
    print("-" * 72)
    print(f"  键 (key)            : {state['key']}")
    print(f"  点播地址 (当前 410) : {state['vod_url']}")
    print(f"  本次下架回执        : {state['seed_receipt_id']}")
    print(f"  指定历史版 (目标)   : {state['target_version_id']}")
    print(f"  目标 SHA-256        : {state['target_sha256']}")
    print("-" * 72)
    print(" 演示交错流程：python3 scripts/demo.py all")
    print(" 仅看冲突拦截：python3 scripts/demo.py conflict")
    print(" 仅看恢复成功：python3 scripts/demo.py recover")
    print("=" * 72)
    print()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        log(f"播种失败：{type(exc).__name__}: {exc}")
        sys.exit(1)
