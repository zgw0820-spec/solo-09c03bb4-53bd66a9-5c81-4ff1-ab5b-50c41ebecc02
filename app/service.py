"""单键恢复领域服务。

不变量：
1. 点播地址 ``/api/v1/vod/{key}`` 永远只服务 ``video_keys.current_version_id``
   指向的那个 MinIO 版本；下架后状态为 OFFLINE，点播返回 410。
2. 恢复必须同时出示“本次下架回执”和“目标版本 ID”；先做状态闸门，
   再实读目标版本核对上传时登记的 SHA-256；全部通过后才切换指针。
3. 校验/读取阶段不写任何状态；提交事务内复检闸门，防止校验期间
   同名新录像抢先发布造成覆盖。
4. 旧回执在新录像发布后重复提交，永远得到 409，不可能替换新录像。
"""
from __future__ import annotations

from typing import Any

from . import errors as err
from .db import Repository
from .storage import (
    ArchiveReadError,
    ArchiveStream,
    ObjectStore,
    hash_archive_stream,
)
from .util import new_receipt_id, now_iso

VOD_PATH_PREFIX = "/api/v1/vod/"


def vod_path(key: str) -> str:
    return f"{VOD_PATH_PREFIX}{key}"


class VideoService:
    def __init__(self, repo: Repository, store: ObjectStore) -> None:
        self.repo = repo
        self.store = store

    # ------------------------------------------------------------ read models
    def key_detail(self, key: str) -> dict[str, Any]:
        ks = self.repo.get_key(key)
        if ks is None:
            raise err.key_not_found(key)
        return self._assemble_key(ks)

    def list_key_details(self) -> list[dict[str, Any]]:
        return [self._assemble_key(ks) for ks in self.repo.list_keys()]

    def list_versions(self, key: str) -> list[dict[str, Any]]:
        if self.repo.get_key(key) is None:
            raise err.key_not_found(key)
        return self.repo.list_versions(key)

    def list_receipts(self, key: str) -> list[dict[str, Any]]:
        if self.repo.get_key(key) is None:
            raise err.key_not_found(key)
        return self.repo.list_receipts(key)

    def _assemble_key(self, ks: dict[str, Any]) -> dict[str, Any]:
        return {
            **ks,
            "versions": self.repo.list_versions(ks["key"]),
            "receipts": self.repo.list_receipts(ks["key"]),
            "vod_url": vod_path(ks["key"]),
        }

    def _current_version_payload(self, ks: dict[str, Any]) -> dict[str, Any]:
        vid = ks.get("current_version_id")
        ver = self.repo.get_version(ks["key"], vid) if vid else None
        return {
            "version_id": vid,
            "sha256": ver["sha256"] if ver else None,
            "size": ver["size"] if ver else None,
            "filename": ver["filename"] if ver else None,
            "created_at": ver["created_at"] if ver else ks.get("updated_at"),
            "published_by": ks.get("published_by"),
            "key_updated_at": ks.get("updated_at"),
        }

    # --------------------------------------------------------------- upload
    def upload(
        self,
        *,
        key: str,
        filename: str | None,
        content_type: str | None,
        fp: Any,
        declared_size: int,
        publish: bool,
        operator: str | None,
        title: str | None,
    ) -> dict[str, Any]:
        """同名上传：写 MinIO 新版本、计算并登记 SHA-256，按需发布到点播指针。"""
        # 确定长度（UploadFile 的 SpooledTemporaryFile 可 seek）。
        try:
            fp.seek(0, 2)
            size = fp.tell()
            fp.seek(0)
        except (OSError, AttributeError):
            size = max(0, declared_size)

        from .storage import HashingReader

        reader = HashingReader(fp)
        version_id = self.store.put_version(
            key, reader, length=size, content_type=content_type
        )
        digest = reader.sha256
        actual_size = reader.bytes_read or size

        ks = self.repo.commit_upload(
            key=key,
            title=title,
            version_id=version_id,
            sha256=digest,
            size=actual_size,
            content_type=content_type,
            filename=filename,
            publish=publish,
            operator=operator,
            ts=now_iso(),
        )
        version = self.repo.get_version(key, version_id)
        assert version is not None
        return {
            "key": key,
            "title": ks.get("title"),
            "status": ks["status"],
            "published": publish,
            "version": version,
            "key_state": self._assemble_key(ks),
        }

    # ------------------------------------------------------------ takedown
    def takedown(self, key: str, reason: str | None, operator: str | None) -> dict[str, Any]:
        ks = self.repo.get_key(key)
        if ks is None:
            raise err.key_not_found(key)

        if ks["status"] == "OFFLINE":
            active = ks.get("active_receipt_id")
            if active:
                raise err.already_taken_down(key, active)
            raise err.AppError(
                409, "KEY_NOT_ONLINE", "该录像当前没有在线点播版本，无法下架", {"key": key}
            )
        if ks["status"] != "ONLINE" or not ks.get("current_version_id"):
            raise err.AppError(
                409,
                "KEY_NOT_ONLINE",
                f"键状态为 {ks['status']}，没有可下架的在线版本",
                {"key": key, "status": ks["status"]},
            )

        live_version_id = ks["current_version_id"]
        live_ver = self.repo.get_version(key, live_version_id)
        if live_ver is None:
            raise err.AppError(
                500,
                "METADATA_INCONSISTENT",
                "点播指针指向的版本摘要记录缺失",
                {"key": key, "current_version_id": live_version_id},
            )

        receipt_id = new_receipt_id()
        ts = now_iso()
        self.repo.commit_takedown(
            key=key,
            receipt_id=receipt_id,
            takedown_version_id=live_version_id,
            takedown_sha256=live_ver["sha256"],
            reason=reason,
            operator=operator,
            ts=ts,
        )
        receipt = self.repo.get_receipt(receipt_id)
        assert receipt is not None
        return {"key": key, "receipt": receipt, "key_state": self.key_detail(key)}

    # ------------------------------------------------------------- publish
    def publish(self, key: str, version_id: str, operator: str | None) -> dict[str, Any]:
        version = self.repo.get_version(key, version_id)
        if version is None:
            raise err.version_not_found(key, version_id)
        ks = self.repo.commit_publish(key=key, version_id=version_id, operator=operator, ts=now_iso())
        assert ks is not None
        return self._assemble_key(ks)

    # ------------------------------------------------------------- recover
    def recover(
        self,
        *,
        key: str,
        receipt_id: str,
        target_version_id: str,
        operator: str | None,
    ) -> dict[str, Any]:
        receipt = self.repo.get_receipt(receipt_id)
        if receipt is None:
            self.repo.record_recovery(
                receipt_id=receipt_id,
                key=key,
                target_version_id=target_version_id,
                result="REJECTED",
                detail={"code": "RECEIPT_NOT_FOUND"},
                operator=operator,
            )
            raise err.receipt_not_found(receipt_id)

        if receipt["key"] != key:
            self.repo.record_recovery(
                receipt_id=receipt_id,
                key=key,
                target_version_id=target_version_id,
                result="REJECTED",
                detail={"code": "RECEIPT_KEY_MISMATCH", "receipt_key": receipt["key"]},
                operator=operator,
            )
            raise err.receipt_key_mismatch(receipt_id, receipt["key"], key)

        target = self.repo.get_version(key, target_version_id)
        if target is None:
            self.repo.record_recovery(
                receipt_id=receipt_id,
                key=key,
                target_version_id=target_version_id,
                result="REJECTED",
                detail={"code": "VERSION_NOT_FOUND"},
                operator=operator,
            )
            raise err.version_not_found(key, target_version_id)

        ks = self.repo.get_key(key)
        if ks is None:
            raise err.key_not_found(key)

        # 第一道闸门：在耗时的归档读取之前判定状态冲突。
        allowed, idempotent, gate_error = self._gate(ks, receipt, target_version_id)
        if not allowed:
            assert gate_error is not None
            self.repo.record_recovery(
                receipt_id=receipt_id,
                key=key,
                target_version_id=target_version_id,
                result="CONFLICT" if gate_error.code == "CONFLICT_NEW_PUBLISHED" else "REJECTED",
                detail={"code": gate_error.code, "details": gate_error.details},
                operator=operator,
            )
            raise gate_error

        # 实读目标版本并核对 SHA-256（同时核对字节数）。
        try:
            stream: ArchiveStream = self.store.open_version(key, target_version_id)
            actual_sha, actual_size = hash_archive_stream(stream)
        except ArchiveReadError as exc:
            self.repo.record_recovery(
                receipt_id=receipt_id,
                key=key,
                target_version_id=target_version_id,
                result="ARCHIVE_READ_FAILED",
                detail={"reason": str(exc)},
                operator=operator,
            )
            raise err.archive_read_failed(key, target_version_id, str(exc)) from exc

        if actual_sha != target["sha256"] or actual_size != target["size"]:
            self.repo.record_recovery(
                receipt_id=receipt_id,
                key=key,
                target_version_id=target_version_id,
                result="DIGEST_MISMATCH",
                detail={
                    "expected_sha256": target["sha256"],
                    "actual_sha256": actual_sha,
                    "expected_size": target["size"],
                    "actual_size": actual_size,
                },
                operator=operator,
            )
            raise err.digest_mismatch(key, target_version_id, target["sha256"], actual_sha)

        # 第二道闸门 + 原子提交：写事务内复检，封堵校验期间的抢先发布。
        outcome = self.repo.apply_recovery(
            key=key,
            receipt_id=receipt_id,
            target_version_id=target_version_id,
            operator=operator,
            ts=now_iso(),
        )
        if outcome["outcome"] != "RESTORED":
            latest = outcome["key"] or ks
            error = self._gate_error(latest, receipt, target_version_id)
            self.repo.record_recovery(
                receipt_id=receipt_id,
                key=key,
                target_version_id=target_version_id,
                result="CONFLICT",
                detail={"code": error.code, "details": error.details,
                        "race": "state changed during archive verification"},
                operator=operator,
            )
            raise error

        restored = outcome["key"]
        return {
            "key": key,
            "receipt_id": receipt_id,
            "target_version_id": target_version_id,
            "sha256": target["sha256"],
            "size": target["size"],
            "verified": True,
            "idempotent": idempotent,
            "status": restored["status"],
            "current_version_id": restored["current_version_id"],
            "restored_at": restored["updated_at"],
            "vod_url": vod_path(key),
        }

    def _gate(
        self, ks: dict[str, Any], receipt: dict[str, Any], target_version_id: str
    ) -> tuple[bool, bool, err.AppError | None]:
        """状态闸门。

        返回 ``(allowed, idempotent, error)``：
        - 下架待恢复（OFFLINE 且活动回执即本回执）→ 放行；
        - 同一回执+同一目标的成功恢复重放 → 放行且标记幂等；
        - 其余状态（新录像已发布、回执被取代等）→ 拒绝并给出错误。
        """
        status = ks["status"]
        if status == "OFFLINE" and ks.get("active_receipt_id") == receipt["receipt_id"]:
            return True, False, None
        if (
            status == "ONLINE"
            and ks.get("published_by") == "recovery"
            and ks.get("source_receipt_id") == receipt["receipt_id"]
            and ks.get("current_version_id") == target_version_id
        ):
            return True, True, None
        return False, False, self._gate_error(ks, receipt, target_version_id)

    def _gate_error(
        self, ks: dict[str, Any], receipt: dict[str, Any], target_version_id: str
    ) -> err.AppError:
        if ks["status"] == "OFFLINE":
            active = ks.get("active_receipt_id")
            if active and active != receipt["receipt_id"]:
                return err.receipt_superseded(ks["key"], receipt["receipt_id"], active)
        if ks["status"] == "ONLINE":
            return err.conflict_new_published(
                ks["key"], receipt["receipt_id"], self._current_version_payload(ks)
            )
        return err.AppError(
            409,
            "RECOVERY_STATE_INVALID",
            f"当前键状态 {ks['status']} 不允许使用该回执恢复",
            {"key": ks["key"], "status": ks["status"],
             "receipt_id": receipt["receipt_id"], "target_version_id": target_version_id},
        )

    # ----------------------------------------------------------------- VOD
    def vod_resolve(self, key: str) -> dict[str, Any]:
        """解析点播地址当前应服务的版本；下架/未发布分别给出明确错误。"""
        ks = self.repo.get_key(key)
        if ks is None:
            raise err.key_not_found(key)

        if ks["status"] == "OFFLINE":
            receipt_id = ks.get("active_receipt_id")
            receipt = self.repo.get_receipt(receipt_id) if receipt_id else None
            raise err.vod_taken_down(
                key,
                receipt_id or "<unknown>",
                receipt["created_at"] if receipt else None,
            )
        if ks["status"] == "UNPUBLISHED":
            raise err.AppError(
                404,
                "VIDEO_NOT_PUBLISHED",
                "录像版本已登记但尚未发布到点播地址",
                {"key": key, "current_version_id": ks.get("current_version_id")},
            )

        version_id = ks.get("current_version_id")
        if not version_id:
            raise err.AppError(
                500, "METADATA_INCONSISTENT", "在线键缺少当前版本指针", {"key": key}
            )
        version = self.repo.get_version(key, version_id)
        if version is None:
            raise err.AppError(
                500,
                "METADATA_INCONSISTENT",
                "点播指针指向的版本摘要记录缺失",
                {"key": key, "current_version_id": version_id},
            )
        meta = self.store.stat_version(key, version_id)
        return {"key_state": ks, "version": version, "meta": meta}
