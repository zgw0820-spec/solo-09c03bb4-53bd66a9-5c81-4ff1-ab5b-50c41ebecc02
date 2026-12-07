#!/usr/bin/env python3
"""恢复与同名上传交错的可演示脚本（仅用 Python 标准库）。

用法：
    python3 scripts/demo.py all        # 种子样例冲突 + 可重复的冲突/恢复循环（默认）
    python3 scripts/demo.py conflict    # 只演示“新录像抢先发布 → 旧回执冲突且重放无效”
    python3 scripts/demo.py recover     # 只演示“下架 → 指定历史版 → 校验通过 → 恢复点播”
    python3 scripts/demo.py status      # 查看种子样例当前状态

环境变量：
    BASE_URL        API 地址（默认 http://localhost:8000）
    DEMO_STATE_PATH 种子状态文件（默认 demo/seed-state.json）
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

try:
    sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
except Exception:
    pass

ROOT = Path(__file__).resolve().parent.parent
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
STATE_PATH = Path(os.environ.get("DEMO_STATE_PATH", str(ROOT / "demo" / "seed-state.json")))
SAMPLES_DIR = ROOT / "samples"

GREEN = "\033[32m"
RED = "\033[31m"
YELLOW = "\033[33m"
CYAN = "\033[36m"
BOLD = "\033[1m"
RESET = "\033[0m"

FAILURES: list[str] = []


def info(msg: str) -> None:
    print(f"{CYAN}  · {msg}{RESET}")


def step(n: int, title: str) -> None:
    print(f"\n{BOLD}{YELLOW}[步骤 {n}] {title}{RESET}")


def ok(msg: str) -> None:
    print(f"{GREEN}  ✅ {msg}{RESET}")


def bad(msg: str) -> None:
    print(f"{RED}  ❌ {msg}{RESET}")
    FAILURES.append(msg)


def expect(condition: bool, msg: str) -> bool:
    if condition:
        ok(msg)
    else:
        bad(msg)
    return condition


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# ------------------------------------------------------------------ HTTP
class Api:
    def __init__(self, base: str) -> None:
        self.base = base

    def call(self, method: str, path: str, payload=None, headers=None, timeout: int = 120):
        data = None
        hdrs = {"Accept": "application/json"}
        if headers:
            hdrs.update(headers)
        if payload is not None:
            if isinstance(payload, (bytes, bytearray)):
                data = bytes(payload)
            else:
                data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                hdrs["Content-Type"] = "application/json; charset=utf-8"
        req = Request(self.base + path, data=data, headers=hdrs, method=method)
        try:
            with urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return resp.status, _headers_from(resp.headers), raw
        except HTTPError as exc:
            return exc.code, _headers_from(exc.headers), exc.read()

    def json(self, method: str, path: str, payload=None):
        status, _headers, raw = self.call(method, path, payload)
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except json.JSONDecodeError:
            body = {"_raw": raw.decode("utf-8", "replace")}
        return status, body

    def upload(self, key: str, sample: Path, *, title: str, publish: bool = True):
        boundary = "----videorecovery-" + uuid.uuid4().hex
        fields = {
            "title": title,
            "publish": "true" if publish else "false",
            "operator": "demo",
        }
        body = bytearray()
        for name, value in fields.items():
            body += f"--{boundary}\r\n".encode()
            body += (
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
            ).encode("utf-8")
        content = sample.read_bytes()
        body += f"--{boundary}\r\n".encode()
        body += (
            f'Content-Disposition: form-data; name="file"; filename="{sample.name}"\r\n'
            f"Content-Type: video/mp4\r\n\r\n"
        ).encode()
        body += content
        body += f"\r\n--{boundary}--\r\n".encode()
        status, _h, raw = self.call(
            "POST",
            f"/api/v1/keys/{quote(key, safe='/')}/uploads",
            payload=bytes(body),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        return status, json.loads(raw.decode("utf-8")) if raw else {}, content


def wait_health(api: Api, attempts: int = 60) -> None:
    for i in range(attempts):
        try:
            status, body = api.json("GET", "/healthz")
            if status == 200 and body.get("status") == "ok":
                ok(f"API 健康检查通过：{BASE_URL}")
                return
        except Exception:
            pass
        time.sleep(1)
    raise SystemExit(f"无法连接 API：{BASE_URL}（请先 docker compose up --build 或启动 uvicorn）")


def error_code(body: dict) -> str | None:
    return (body.get("error") or {}).get("code")


class Headers(dict):
    """大小写不敏感的响应头映射（uvicorn/h11 实际发送小写头名）。"""

    def __getitem__(self, key):  # type: ignore[override]
        return super().__getitem__(str(key).lower())

    def get(self, key, default=None):  # type: ignore[override]
        return super().get(str(key).lower(), default)


def _headers_from(message) -> Headers:
    return Headers((k.lower(), v) for k, v in message.items())


# ------------------------------------------------------------- scenarios
def scenario_seed_conflict(api: Api, state: dict) -> None:
    """使用 Compose 播种的“已下架样例”演示交错冲突（仅在种子仍 pristine 时）。"""
    key = state["key"]
    receipt_id = state["seed_receipt_id"]
    target_id = state["target_version_id"]
    new_sample = ROOT / state["samples"]["new"]

    step(1, f"种子样例当前状态：{key}")
    status, detail = api.json("GET", f"/api/v1/keys/{quote(key, safe='/')}")
    if status != 200:
        bad(f"读取种子键失败：HTTP {status} {detail}")
        return
    if detail["status"] != "OFFLINE" or detail.get("active_receipt_id") != receipt_id:
        info(f"种子样例已被之前的演示改动（status={detail['status']}），"
             "跳过种子冲突；下面的独立循环会完整复现交错。"
             "如需复位：./scripts/reset-demo.sh")
        return

    expect(detail["status"] == "OFFLINE", "种子样例处于 OFFLINE（已下架）状态")
    expect(detail["active_receipt_id"] == receipt_id, f"活动回执 = {receipt_id}")
    info(f"回执绑定的下架时版本：{state.get('takedown_version_id')}")
    info(f"库管指定要恢复的历史版：{target_id}（上传时登记摘要 {state['target_sha256'][:24]}…）")

    step(2, "点播地址在下架后应返回 410")
    status, _h, raw = api.call("GET", f"/api/v1/vod/{quote(key, safe='/')}")
    body = json.loads(raw.decode())
    expect(status == 410 and error_code(body) == "VIDEO_TAKEN_DOWN",
           f"GET 点播地址 → 410 VIDEO_TAKEN_DOWN（实际 {status} {error_code(body)}）")

    step(3, "同名新录像抢先上传并发布（交错事件）")
    new_sha = sha256_file(new_sample)
    status, up, new_bytes = api.upload(
        key, new_sample, title="同名新录像-抢先发布版（演示）"
    )
    expect(status == 201, f"同名上传成功 HTTP {status}")
    if status != 201:
        print(json.dumps(up, ensure_ascii=False, indent=2))
        return
    new_vid = up["version"]["version_id"]
    expect(up["version"]["sha256"] == new_sha,
           "上传时登记的 SHA-256 与本地新录像一致")
    expect(up["key_state"]["status"] == "ONLINE", "上传即发布，点播指针已指向新录像")
    info(f"新录像版本 ID：{new_vid}")

    step(4, "库管持旧回执 + 旧历史版申请恢复 → 必须冲突")
    status, body = api.json("POST", f"/api/v1/keys/{quote(key, safe='/')}/recover", {
        "receipt_id": receipt_id,
        "target_version_id": target_id,
        "operator": "demo-librarian",
    })
    expect(status == 409 and error_code(body) == "CONFLICT_NEW_PUBLISHED",
           f"恢复被拒：HTTP 409 CONFLICT_NEW_PUBLISHED（实际 {status} {error_code(body)}）")
    cur = ((body.get("error") or {}).get("details") or {}).get("current_version") or {}
    expect(cur.get("version_id") == new_vid,
           "冲突详情明确指出当前在线的是抢先发布的新版本")

    step(5, "旧回执重送 → 仍然冲突，不能替换新录像")
    status2, body2 = api.json("POST", f"/api/v1/keys/{quote(key, safe='/')}/recover", {
        "receipt_id": receipt_id,
        "target_version_id": target_id,
    })
    expect(status2 == 409 and error_code(body2) == "CONFLICT_NEW_PUBLISHED",
           f"旧回执重送仍为 409 CONFLICT_NEW_PUBLISHED（实际 {status2} {error_code(body2)}）")

    step(6, "点播地址实际服务的是新录像（实读字节核对）")
    status, headers, raw = api.call("GET", f"/api/v1/vod/{quote(key, safe='/')}")
    expect(status == 200, f"点播恢复可访问 HTTP 200（实际 {status}）")
    expect(hashlib.sha256(raw).hexdigest() == new_sha,
           "点播返回字节的 SHA-256 == 新录像文件摘要（旧版本未被替换上线）")
    expect(headers.get("X-Version-Id") == new_vid,
           f"响应头 X-Version-Id = 新版本 {new_vid}")


def scenario_interleaving_cycle(api: Api) -> None:
    """可重复的完整交错循环：v1 原始 → v2 精剪 → 下架 → 新同名发布 → 恢复冲突。"""
    key = f"videos/demo-conflict-{int(time.time())}-{uuid.uuid4().hex[:6]}.mp4"
    original = SAMPLES_DIR / "robotics-lecture-original.mp4"
    cut = SAMPLES_DIR / "robotics-lecture-cut.mp4"
    new = SAMPLES_DIR / "robotics-lecture-new.mp4"

    step(1, f"独立键上构造历史版本链：{key}")
    s1, up1, _ = api.upload(key, original, title="交错循环-原始版")
    expect(s1 == 201, f"上传原始历史版 v1（HTTP {s1}）")
    v1 = up1["version"]["version_id"]
    sha1 = up1["version"]["sha256"]

    s2, up2, _ = api.upload(key, cut, title="交错循环-精剪版")
    expect(s2 == 201, f"上传精剪版 v2 并发布（HTTP {s2}）")
    v2 = up2["version"]["version_id"]

    step(2, "对当前在线的 v2 下架，取得回执")
    s, td = api.json("POST", f"/api/v1/keys/{quote(key, safe='/')}/takedown",
                     {"reason": "演示误下架", "operator": "demo"})
    expect(s == 200, f"下架成功（HTTP {s}）")
    receipt_id = td["receipt"]["receipt_id"]
    expect(td["receipt"]["takedown_version_id"] == v2, "回执绑定下架时在线版本 v2")
    info(f"回执 {receipt_id}")

    s, _h, raw = api.call("GET", f"/api/v1/vod/{quote(key, safe='/')}")
    body = json.loads(raw.decode())
    expect(s == 410 and error_code(body) == "VIDEO_TAKEN_DOWN", "下架后点播 410")

    step(3, "同名新录像抢先发布")
    new_sha = sha256_file(new)
    s, upn, _ = api.upload(key, new, title="交错循环-同名新录像")
    expect(s == 201, f"新录像上传发布成功（HTTP {s}）")
    vnew = upn["version"]["version_id"]
    expect(upn["version"]["sha256"] == new_sha, "新录像摘要已登记")

    step(4, "用旧回执指定 v1 恢复 → 409；重放仍 409")
    s, body = api.json("POST", f"/api/v1/keys/{quote(key, safe='/')}/recover",
                       {"receipt_id": receipt_id, "target_version_id": v1})
    expect(s == 409 and error_code(body) == "CONFLICT_NEW_PUBLISHED",
           f"恢复报冲突（HTTP {s} {error_code(body)}）")
    s, body2 = api.json("POST", f"/api/v1/keys/{quote(key, safe='/')}/recover",
                         {"receipt_id": receipt_id, "target_version_id": v1})
    expect(s == 409 and error_code(body2) == "CONFLICT_NEW_PUBLISHED",
           "旧回执重送依旧冲突")

    step(5, "点播字节确认为新录像")
    s, _h, raw = api.call("GET", f"/api/v1/vod/{quote(key, safe='/')}")
    expect(s == 200 and hashlib.sha256(raw).hexdigest() == new_sha,
           "原点播地址服务的是抢先发布的新录像")
    info(f"本循环键：{key}（可在 GET /api/v1/keys 与 /recovery-records 查看审计）")


def scenario_recover_success(api: Api) -> None:
    """快乐路径：下架后指定历史版，实读校验通过 → 恢复原点播地址。"""
    key = f"videos/demo-recover-{int(time.time())}-{uuid.uuid4().hex[:6]}.mp4"
    original = SAMPLES_DIR / "robotics-lecture-original.mp4"
    cut = SAMPLES_DIR / "robotics-lecture-cut.mp4"

    step(1, f"构造版本链并下架：{key}")
    s, up1, _ = api.upload(key, original, title="恢复演示-原始历史版")
    expect(s == 201, f"上传原始版（HTTP {s}）")
    v1 = up1["version"]["version_id"]
    sha1 = sha256_file(original)
    expect(up1["version"]["sha256"] == sha1, "上传登记摘要 = 本地文件 SHA-256")

    s, up2, _ = api.upload(key, cut, title="恢复演示-后续精剪版")
    expect(s == 201, f"上传精剪版并成为当前版本（HTTP {s}）")
    v2 = up2["version"]["version_id"]

    s, td = api.json("POST", f"/api/v1/keys/{quote(key, safe='/')}/takedown",
                     {"reason": "库管发现误下架，要求恢复原始版", "operator": "librarian"})
    expect(s == 200, f"下架并取得回执（HTTP {s}）")
    receipt_id = td["receipt"]["receipt_id"]
    info(f"回执 {receipt_id}，下架时在线版本 {v2}")

    s, _h, raw = api.call("GET", f"/api/v1/vod/{quote(key, safe='/')}")
    expect(s == 410, f"下架期间点播不可用（HTTP {s}）")

    step(2, "凭回执 + 指定历史版 v1 申请恢复（服务端实读 MinIO 并核对 SHA-256）")
    t0 = time.time()
    s, rec = api.json("POST", f"/api/v1/keys/{quote(key, safe='/')}/recover", {
        "receipt_id": receipt_id,
        "target_version_id": v1,
        "operator": "librarian",
    })
    elapsed = time.time() - t0
    expect(s == 200, f"恢复成功 HTTP 200（耗时 {elapsed:.2f}s）")
    if s == 200:
        expect(rec.get("verified") is True, "响应标记 verified=true（实读摘要核对通过）")
        expect(rec.get("sha256") == sha1, "恢复响应中的 SHA-256 与原始版一致")
        expect(rec.get("current_version_id") == v1, "点播指针已切回指定历史版 v1")
        info(f"恢复时间 {rec.get('restored_at')}，点播路径 {rec.get('vod_url')}")

    step(3, "从原点播地址实拉字节，核对与原始样例完全一致")
    s, headers, raw = api.call("GET", f"/api/v1/vod/{quote(key, safe='/')}")
    actual_sha = hashlib.sha256(raw).hexdigest()
    expect(s == 200, f"点播 200（实际 {s}）")
    expect(actual_sha == sha1, f"点播字节 SHA-256 匹配原始历史版（{actual_sha[:16]}…）")
    expect(headers.get("X-Version-Id") == v1, "X-Version-Id 指向恢复的历史版本")
    expect(headers.get("X-Content-SHA256") == sha1, "响应头携带已核对的摘要")

    step(4, "同一恢复请求重放 → 幂等成功，不产生副作用")
    s, rec2 = api.json("POST", f"/api/v1/keys/{quote(key, safe='/')}/recover", {
        "receipt_id": receipt_id,
        "target_version_id": v1,
    })
    expect(s == 200 and rec2.get("idempotent") is True,
           f"相同请求重放幂等返回（HTTP {s}, idempotent={rec2.get('idempotent')}）")


def scenario_status(api: Api) -> None:
    if not STATE_PATH.exists():
        print(f"未找到种子状态文件 {STATE_PATH}；若用 Docker 启动，请先等待 seed 服务完成。")
        return
    state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    print(json.dumps(state, ensure_ascii=False, indent=2))
    key = state["key"]
    s, detail = api.json("GET", f"/api/v1/keys/{quote(key, safe='/')}")
    if s == 200:
        print("\n当前键状态：")
        print(json.dumps({
            "key": detail["key"], "status": detail["status"],
            "current_version_id": detail.get("current_version_id"),
            "active_receipt_id": detail.get("active_receipt_id"),
            "versions": [{"version_id": v["version_id"], "sha256": v["sha256"][:20],
                          "size": v["size"], "filename": v.get("filename")}
                         for v in detail["versions"]],
            "receipts": [r["receipt_id"] for r in detail["receipts"]],
        }, ensure_ascii=False, indent=2))


def main() -> int:
    parser = argparse.ArgumentParser(description="恢复/上传交错演示")
    parser.add_argument("mode", nargs="?", default="all",
                        choices=["all", "conflict", "recover", "status"])
    args = parser.parse_args()

    print(f"{BOLD}单键录像恢复 · 交错演示{RESET}  API={BASE_URL}")
    api = Api(BASE_URL)
    wait_health(api)

    if args.mode == "status":
        scenario_status(api)
        return 0

    if args.mode in ("all", "conflict"):
        state = None
        if STATE_PATH.exists():
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        else:
            info(f"种子状态文件不存在（{STATE_PATH}），将仅运行独立循环。")
        if state:
            print(f"\n{BOLD}═══ 第一幕：Compose 已下架样例 vs 同名新录像 ═══{RESET}")
            scenario_seed_conflict(api, state)
        print(f"\n{BOLD}═══ 第二幕：可重复的冲突交错循环 ═══{RESET}")
        scenario_interleaving_cycle(api)

    if args.mode in ("all", "recover"):
        print(f"\n{BOLD}═══ 第三幕：指定历史版恢复成功（摘要校验通过）═══{RESET}")
        scenario_recover_success(api)

    print("\n" + "=" * 72)
    if FAILURES:
        print(f"{RED}演示中有 {len(FAILURES)} 项断言未通过：{RESET}")
        for f in FAILURES:
            print(f"  - {f}")
        return 1
    print(f"{GREEN}{BOLD}全部演示断言通过 ✅{RESET}")
    print("可查看审计：curl -s http://localhost:8000/api/v1/recovery-records | jq .")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
