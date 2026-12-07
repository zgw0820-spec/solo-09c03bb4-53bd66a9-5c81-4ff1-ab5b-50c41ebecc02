"""运行配置：全部来自环境变量，便于 Docker Compose 与本地直跑。"""
from __future__ import annotations

import os
from dataclasses import dataclass


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Settings:
    # MinIO / S3
    minio_endpoint: str = os.environ.get("MINIO_ENDPOINT", "127.0.0.1:9000")
    minio_access_key: str = os.environ.get("MINIO_ACCESS_KEY", "minioadmin")
    minio_secret_key: str = os.environ.get("MINIO_SECRET_KEY", "minioadmin")
    minio_secure: bool = _env_bool("MINIO_SECURE", False)
    minio_bucket: str = os.environ.get("MINIO_BUCKET", "videos")

    # 元数据 SQLite（回执、版本摘要、键状态、审计）
    database_path: str = os.environ.get("DATABASE_PATH", ".runtime/state.db")

    # 种子样例
    seed_key: str = os.environ.get("SEED_KEY", "videos/robotics-lecture.mp4")
    seed_api_base: str = os.environ.get("SEED_API_BASE", "http://127.0.0.1:8000")
    public_api_base: str = os.environ.get("PUBLIC_API_BASE", "http://localhost:8000")
    demo_state_path: str = os.environ.get("DEMO_STATE_PATH", "demo/seed-state.json")

    # 启动时等待 MinIO 的重试
    storage_ready_attempts: int = int(os.environ.get("STORAGE_READY_ATTEMPTS", "40"))
    storage_ready_interval: float = float(os.environ.get("STORAGE_READY_INTERVAL", "1.0"))


settings = Settings()
