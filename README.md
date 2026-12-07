# 单键录像恢复 API（FastAPI + 版本控制 MinIO）

> 场景：录像被误下架后，库管需要让**指定的历史版本**回到**原来的点播地址**。
> 点播与同名上传都经过本服务；上传时登记 SHA-256；恢复必须出示**本次下架回执**
> 和**目标版本 ID**，服务端**实读该 MinIO 版本并核对摘要**，通过后才切换点播指针。
> 若取档失败或摘要不符，点播状态保持不变；若同名新录像已抢先发布，恢复报冲突，
> 旧回执反复重送也不能替换新录像。

## 1. 核心设计

### 1.1 单键 + 版本链 + 稳定点播地址

- 每个录像对应一个 MinIO 对象键 `key`（如 `videos/robotics-lecture.mp4`）。
- 桶 `videos` **开启版本控制**：每次同名上传都产生一个不可变的 `version_id`，
  历史版本永不覆盖、永不删除。
- 原点播地址固定为 `GET /api/v1/vod/{key}`；服务内保存“当前发布指针”
  `video_keys.current_version_id`，点播时代理该指针指向的**精确版本**
  （`get_object(..., version_id=...)`），支持 Range 拖拽。
- SQLite（`/data/state.db`）保存：键状态、版本摘要登记、下架回执、
  恢复尝试记录、审计事件。

### 1.2 状态机（每个 key）

```
            上传(默认发布)                下架 takedown
  (不存在) ───────────────► ONLINE ──────────────────► OFFLINE
                              ▲                          │
                              │ 恢复成功(回执+目标版本)   │ 恢复校验通过并提交
                              └──────────────────────────┘
  上传 publish=false → UNPUBLISHED → POST /publish → ONLINE
  OFFLINE 期间同名上传并发布 → ONLINE（published_by=upload，旧回执随即失效为冲突）
  ONLINE(恢复产生) 用同一回执+同一目标重放 → 幂等成功
  恢复后再次下架 → 新回执；旧回执再用 → 409 RECEIPT_SUPERSEDED
```

### 1.3 恢复的安全闸门（`POST /api/v1/keys/{key}/recover`）

请求体：

```json
{ "receipt_id": "RCP-20261207-ABCD12", "target_version_id": "MinIO-version-id", "operator": "lib" }
```

服务端按顺序执行：

1. 回执存在且属于该 key；目标版本属于该 key（否则 404/400）。
2. **状态闸门**：仅当 key 处于 `OFFLINE` 且活动回执就是本次回执时放行；
   若当前已 `ONLINE` 且当前版本不是“本回执恢复出来的同一目标”，
   一律 `409 CONFLICT_NEW_PUBLISHED`（响应里带抢先版本的 ID/摘要/时间）。
   旧回执重放走同一判定，结果不变。
3. **实读校验**：用 `version_id` 从 MinIO 完整读取目标版本，流式计算 SHA-256
   与字节数，和上传时登记的摘要比对。
   - 取档异常 → `502 ARCHIVE_READ_FAILED`；
   - 摘要/尺寸不符 → `422 DIGEST_MISMATCH`（回显 expected/actual）。
   - 两种失败都**不写任何状态**，点播仍是下架/原状态。
4. **原子提交 + 二次复检**：在 SQLite `BEGIN IMMEDIATE` 事务内再次检查闸门
   （封堵“校验期间新录像抢先发布”的 TOCTOU 窗口），通过后才把指针切到目标版本、
   写入 `RESTORED` 恢复记录与 `RECOVER` 审计。若竞态落败，返回 409 且不覆盖新录像。

### 1.4 回执内容

下架接口生成 `RCP-<UTC时间>-<随机>` 回执，绑定：键、下架时在线版本
`takedown_version_id` 及其 SHA-256、原因、操作人、时间。回执是恢复的必要凭证，
也是“本次下架”与后续发布顺序的判定锚点。

## 2. Docker Compose 一键启动（推荐）

要求：Docker + Docker Compose v2。

```bash
# 在仓库根目录
docker compose up -d --build
```

启动的服务：

| 服务 | 作用 | 端口 |
| --- | --- | --- |
| `minio` | 版本控制对象存储（官方 `minio/minio`） | API `9000`，控制台 `9001`（minioadmin/minioadmin） |
| `minio-init` | 建桶 `videos` 并 `mc version enable` | 一次性 |
| `api` | FastAPI 服务 | `8000` |
| `seed` | 经 API 播种“已下架样例”，写 `demo/seed-state.json` | 一次性 |

等待约 10–30 秒后：

- API 文档：<http://localhost:8000/docs>
- 健康检查：<http://localhost:8000/healthz>、<http://localhost:8000/readyz>
- MinIO 控制台：<http://localhost:9001>（桶 `videos` → 可看到对象的多个版本）
- 种子状态：`demo/seed-state.json`（含回执 ID、目标版本 ID、摘要、样例路径）

> 端口/凭证可用环境变量覆盖：`API_PORT`、`MINIO_API_PORT`、`MINIO_CONSOLE_PORT`、
> `MINIO_ROOT_USER`、`MINIO_ROOT_PASSWORD`、`MINIO_BUCKET`、`PUBLIC_API_BASE`。

### 演示恢复与上传交错

```bash
./scripts/demo.sh all         # 完整三幕（见下）
./scripts/demo.sh conflict    # 只演冲突拦截与旧回执重放
./scripts/demo.sh recover      # 只演指定历史版恢复成功
./scripts/demo.sh status      # 查看种子样例当前状态
```

`demo.py` 只用 Python 标准库，宿主有 `python3` 即可。三幕内容：

1. **种子样例冲突**：读取 Compose 播种的已下架键
   `videos/robotics-lecture.mp4`（已有回执 R0、目标原始版 v1）；
   先验证点播 410 → 上传同名新录像 `robotics-lecture-new.mp4` 并发布 →
   持 R0+v1 恢复得到 `409 CONFLICT_NEW_PUBLISHED` → 原样重放仍 409 →
   实拉点播字节，SHA-256 等于新录像，证明旧回执无法替换新录像。
2. **可重复的交错循环**：在随机唯一键上完整走
   `v1 原始 → v2 精剪 → 下架取回执 → 同名新录像抢先发布 → 恢复冲突 + 重放冲突 → 点播是新录像`。
3. **恢复成功**：随机唯一键上 `v1 → v2 → 下架 → 凭回执恢复指定 v1 →
   服务端校验通过 → 从点播地址实拉字节比对 SHA-256 与 v1 完全一致 →
   同请求重放返回 `idempotent=true`。

重复演示若第一幕种子已被改动，脚本会自动跳过种子第一幕并用第二幕的独立循环复现；
想让种子样例回到初始“已下架”状态：

```bash
./scripts/reset-demo.sh       # docker compose down -v 后重新构建、播种
```

### 跑自测

```bash
./scripts/selftest.sh
```

有 Docker 时：构建启动栈 → 在 `api` 容器内运行全部 pytest
（含对 `http://api:8000` 真实栈的 live 用例）→ 宿主运行 `demo.py all` 断言。

## 3. API 一览

基础前缀 `/api/v1`，交互式文档见 `/docs`。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` / `/readyz` | 存活 / 就绪（DB + MinIO） |
| `GET` | `/keys` | 全部键及状态、当前版本 |
| `GET` | `/keys/{key}` | 单键详情（版本链 + 回执 + 点播路径） |
| `GET` | `/keys/{key}/versions` | 历史版本（`version_id`、登记的 `sha256`、大小、时间） |
| `GET` | `/keys/{key}/receipts` | 下架回执列表 |
| `POST` | `/keys/{key}/uploads` | multipart 上传：`file` + 表单 `title?`、`publish=true`(默认)、`operator?` |
| `POST` | `/keys/{key}/takedown` | 下架，body `{"reason?","operator?"}` → 回执 |
| `POST` | `/keys/{key}/recover` | 恢复，body `{"receipt_id","target_version_id","operator?"}` |
| `POST` | `/keys/{key}/publish` | 把已登记版本发布到点播指针（配合 `publish=false` 上传） |
| `GET` | `/keys/{key}/recovery-records`? 实际为 `/recovery-records?key=` | 恢复尝试审计 |
| `GET` | `/audit?key=` | 关键动作审计事件 |
| `GET/HEAD` | `/vod/{key}` | 原点播地址代理当前版本，支持 `Range` |

`{key}` 可含 `/`（如 `videos/robotics-lecture.mp4`）。

### 手工 curl 示例

```bash
BASE=http://localhost:8000
KEY=videos/robotics-lecture.mp4

# 1) 查看种子样例（拿到回执与目标版本）
jq . $PWD/demo/seed-state.json
RID=$(jq -r .seed_receipt_id demo/seed-state.json)
TVID=$(jq -r .target_version_id demo/seed-state.json)

# 2) 下架期间点播 → 410
curl -i $BASE/api/v1/vod/$KEY

# 3) （交错）上传同名新录像
curl -s -X POST $BASE/api/v1/keys/$KEY/uploads \
  -F "file=@samples/robotics-lecture-new.mp4;type=video/mp4" \
  -F "title=同名新录像" -F "publish=true"

# 4) 旧回执恢复 → 409
curl -s -X POST $BASE/api/v1/keys/$KEY/recover \
  -H 'Content-Type: application/json' \
  -d "{\"receipt_id\":\"$RID\",\"target_version_id\":\"$TVID\"}" | jq .

# 5) 正常恢复流程（对一个新键）
curl -s -X POST $BASE/api/v1/keys/demo/manual.mp4/uploads \
  -F "file=@samples/robotics-lecture-original.mp4;type=video/mp4"
curl -s -X POST $BASE/api/v1/keys/demo/manual.mp4/takedown -H 'Content-Type: application/json' -d '{"reason":"误下架"}'
# 从返回取 receipt_id 与最初版本 version_id 后：
curl -s -X POST $BASE/api/v1/keys/demo/manual.mp4/recover \
  -H 'Content-Type: application/json' \
  -d '{"receipt_id":"RCP-...","target_version_id":"..."}' | jq .

# 6) 从点播地址拉取并核对摘要
curl -s $BASE/api/v1/vod/demo/manual.mp4 -o /tmp/back.mp4
sha256sum /tmp/back.mp4 samples/robotics-lecture-original.mp4
```

错误响应统一为：

```json
{ "error": { "code": "CONFLICT_NEW_PUBLISHED", "message": "...", "details": { } } }
```

主要错误码：`VIDEO_TAKEN_DOWN`(410)、`CONFLICT_NEW_PUBLISHED`(409)、
`RECEIPT_SUPERSEDED`(409)、`ALREADY_TAKEN_DOWN`(409)、`DIGEST_MISMATCH`(422)、
`ARCHIVE_READ_FAILED`(502)、`RECEIPT_NOT_FOUND`(404)、`VERSION_NOT_FOUND`(404)、
`RECEIPT_KEY_MISMATCH`(400)、`VALIDATION_ERROR`(422)。

## 4. 随仓样例

`samples/` 内是三个真实可播放的短小 MP4（H.264/AAC，由 `scripts/make-samples.sh`
用 ffmpeg 生成，字节互不相同）：

| 文件 | 角色 |
| --- | --- |
| `robotics-lecture-original.mp4` | 原始历史版 v1（恢复目标） |
| `robotics-lecture-cut.mp4` | 精剪版 v2（种子下架时的在线版本） |
| `robotics-lecture-new.mp4` | 同名新录像（抢先发布，触发冲突） |

镜像构建时会把 `samples/` 复制进 API 镜像，`seed` 容器直接上传它们；
本地重新生成：`./scripts/make-samples.sh [ffmpeg路径]`。

## 5. 本地无 Docker 自测（本仓库开发验证方式）

当前开发环境没有 Docker 守护进程，因此我用“真实 FastAPI/uvicorn + 真实 minio-py
客户端 + moto 的 S3（含版本控制）”做端到端验证：

```bash
python3 -m venv .venv --without-pip
curl -sSL https://bootstrap.pypa.io/get-pip.py -o /tmp/get-pip.py
.venv/bin/python -I /tmp/get-pip.py -q
.venv/bin/pip install -r requirements.txt 'moto[server]' pytest

# 终端 A：moto S3（监听 9000）
.venv/bin/moto_server -H 127.0.0.1 -p 9000

# 终端 B：API（指向 moto，SQLite 用本地文件）
MINIO_ENDPOINT=127.0.0.1:9000 \
MINIO_ACCESS_KEY=minioadmin MINIO_SECRET_KEY=minioadmin \
DATABASE_PATH=.runtime/state.db \
.venv/bin/python -m uvicorn app.main:app --host 127.0.0.1 --port 8000

# 终端 C：播种 + 演示 + 测试
.venv/bin/python -m app.seed_demo
python3 scripts/demo.py all
BASE_URL=http://127.0.0.1:8000 .venv/bin/python -m pytest -q tests
.venv/bin/python -m pytest -q tests            # 离线 FakeStore 单元测试
```

> 说明：moto 用于本地替代 MinIO 验证 S3 版本语义与 minio-py 链路；
> 交付的 Compose 栈使用官方 `minio/minio`，版本控制由 `minio-init` 与
> API 启动时的 `ensure_bucket()` 双重开启。

## 6. 配置项（环境变量）

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `MINIO_ENDPOINT` | `127.0.0.1:9000`（Compose 内 `minio:9000`） | MinIO/S3 地址 |
| `MINIO_ACCESS_KEY` / `MINIO_SECRET_KEY` | `minioadmin/minioadmin` | 凭据 |
| `MINIO_SECURE` | `false` | 是否 HTTPS |
| `MINIO_BUCKET` | `videos` | 桶名（启动自动建桶并开版本控制） |
| `DATABASE_PATH` | `.runtime/state.db`（容器 `/data/state.db`） | SQLite 路径 |
| `STORAGE_READY_ATTEMPTS/INTERVAL` | `40 / 1.0` | 启动等待 MinIO 重试 |
| `SEED_KEY` | `videos/robotics-lecture.mp4` | 种子样例键 |
| `SEED_API_BASE` | `http://127.0.0.1:8000`（Compose 内 `http://api:8000`） | seed 访问 API 的地址 |
| `PUBLIC_API_BASE` | `http://localhost:8000` | 写入 `demo/seed-state.json` 的对外地址 |

## 7. 测试覆盖

- `tests/test_recovery_unit.py`（14 项，FastAPI TestClient + 内存假版本存储）：
  上传摘要登记、下架回执快照、410、指定历史版恢复、冲突与重放、
  摘要不符保持下架、取档失败保持下架、未知回执/版本/跨键回执、
  回执被取代、幂等重放、Range/HEAD/416、`publish=false` 与补发布、
  参数校验，以及**校验期间并发抢先上传的 TOCTOU 竞态**（提交闸门检出 409）。
- `tests/test_live_stack.py`（`BASE_URL` 存在时启用）：对运行中的栈做
  随机字节全链路（含 300KB 对象、真实 Range、冲突重放、审计、种子样例 410）。

## 8. 已完成 / 未完成与边界

**已完成**：完整可运行的 FastAPI 服务、MinIO 版本化存储接入、SQLite 元数据与审计、
回执/恢复/冲突/摘要校验/状态保持/竞态复检、点播代理（含 Range）、
Docker Compose 全栈与一次性种子、三个真实样例视频、零依赖交错演示脚本、
shell 自测/重置脚本、14 项离线测试 + live 集成测试，并在本机用 moto S3
完成端到端实测（无 Docker 守护进程，未能在本机实际 `docker compose up`）。

**未做/简化**：
- 未引入鉴权/多租户与操作人身份体系（`operator` 仅作审计字段）；
- 未做视频转码/缩略图/HLS，点播为原始字节代理（支持 Range，可直接播放 MP4）；
- SQLite 适用于单实例演示与中小规模；多副本部署需换 Postgres 等；
- 摘要校验只在恢复时对目标版本全量实读核对（点播播放不重复算摘要）；
- 本机环境无 Docker，Compose 文件已做静态/配置校验但未在该环境实跑；
  交付目标环境若有 Docker，`./scripts/selftest.sh` 会在容器内完成全部验证。
