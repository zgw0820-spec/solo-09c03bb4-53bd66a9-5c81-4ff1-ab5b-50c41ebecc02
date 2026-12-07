"""统一的业务错误与 HTTP 异常处理。"""
from __future__ import annotations

from typing import Any


class AppError(Exception):
    """所有可预期的业务错误；由全局处理器转成统一 JSON 结构。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details: dict[str, Any] = details or {}

    def to_payload(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message, "details": self.details}}


# 常用错误工厂，保证错误码稳定，便于脚本/测试断言。
def receipt_not_found(receipt_id: str) -> AppError:
    return AppError(
        404,
        "RECEIPT_NOT_FOUND",
        f"下架回执不存在：{receipt_id}",
        {"receipt_id": receipt_id},
    )


def receipt_key_mismatch(receipt_id: str, receipt_key: str, path_key: str) -> AppError:
    return AppError(
        400,
        "RECEIPT_KEY_MISMATCH",
        "下架回执与 URL 中的录像键不一致",
        {"receipt_id": receipt_id, "receipt_key": receipt_key, "key": path_key},
    )


def version_not_found(key: str, version_id: str) -> AppError:
    return AppError(
        404,
        "VERSION_NOT_FOUND",
        f"目标版本不存在：key={key} version_id={version_id}",
        {"key": key, "target_version_id": version_id},
    )


def key_not_found(key: str) -> AppError:
    return AppError(404, "VIDEO_NOT_FOUND", f"录像键从未上传：{key}", {"key": key})


def already_taken_down(key: str, receipt_id: str) -> AppError:
    return AppError(
        409,
        "ALREADY_TAKEN_DOWN",
        "该录像当前已处于下架状态，请勿重复下架；请使用有效回执走恢复流程",
        {"key": key, "active_receipt_id": receipt_id},
    )


def conflict_new_published(
    key: str,
    receipt_id: str,
    current: dict[str, Any],
) -> AppError:
    return AppError(
        409,
        "CONFLICT_NEW_PUBLISHED",
        "本次下架之后已有同名新录像发布到原点播地址；旧回执不能覆盖或替换新录像",
        {
            "key": key,
            "receipt_id": receipt_id,
            "current_version": current,
            "hint": "如确需回滚，请对当前在线版本重新下架并取得新回执",
        },
    )


def receipt_superseded(key: str, receipt_id: str, active_receipt_id: str) -> AppError:
    return AppError(
        409,
        "RECEIPT_SUPERSEDED",
        "该回执已被更新的下架回执取代，不能用于当前下架状态的恢复",
        {
            "key": key,
            "receipt_id": receipt_id,
            "active_receipt_id": active_receipt_id,
        },
    )


def digest_mismatch(
    key: str,
    version_id: str,
    expected: str,
    actual: str,
) -> AppError:
    return AppError(
        422,
        "DIGEST_MISMATCH",
        "实读版本的 SHA-256 与上传时登记的摘要不符，已拒绝恢复，点播状态保持不变",
        {
            "key": key,
            "version_id": version_id,
            "expected_sha256": expected,
            "actual_sha256": actual,
        },
    )


def archive_read_failed(key: str, version_id: str, reason: str) -> AppError:
    return AppError(
        502,
        "ARCHIVE_READ_FAILED",
        "从版本化对象存储读取目标版本失败，已拒绝恢复，点播状态保持不变",
        {"key": key, "version_id": version_id, "reason": reason},
    )


def vod_taken_down(key: str, receipt_id: str, takedown_at: str | None) -> AppError:
    return AppError(
        410,
        "VIDEO_TAKEN_DOWN",
        "该录像已下架，原点播地址当前不提供播放",
        {"key": key, "receipt_id": receipt_id, "takedown_at": takedown_at},
    )
